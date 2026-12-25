"""Realtime voltage stream from the Ting SignalR hub (~4 samples/second).

Subscribe to voltage and optional quality elements on a single connection.
Avoid cross-client release on connect and disconnect. Protocol references:
https://github.com/ttammann/Whisker-Ting-Exporter/blob/main/docs/design.md
https://github.com/sstangle73/ting-recorder/blob/main/ting_recorder/decode.py
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
from collections import Counter, OrderedDict, deque
from datetime import UTC, datetime
from pathlib import Path
import time
from collections.abc import Awaitable, Callable

import aiohttp
import msgpack

from . import protocol
from .const import BUCKET_SECONDS, DATA_DIR, SIGNALR_URL
from .protocol import SignalRProtocolError, VoltageData

_LOGGER = logging.getLogger(__name__)

PING_INTERVAL = 3
STALE_SECONDS = 30
FIRST_DATA_GRACE = 60
MIN_DELAY, MAX_DELAY, REJECTED_DELAY = 5, 300, 1800

OnSample = Callable[[str, VoltageData], None]
OnStatus = Callable[[str, str, str | None], None]
Creds = Callable[[], Awaitable[tuple[str, int]]]


class StreamDiagnostics:
    """Touch DATA_DIR/stream.trace to inspect ten minutes of incoming schemas."""

    def __init__(self):
        self.marker = Path(DATA_DIR) / "stream.trace"
        self.check_at = self.report_at = self.until = 0.0
        self.counts = Counter()

    def observe(self, message):
        now = time.monotonic()
        if now >= self.check_at:
            self.check_at = now + 3
            try:
                remaining = self.marker.stat().st_mtime + 600 - time.time()
            except OSError:
                remaining = 0
            self.until = now + max(0, min(600, remaining))
        if now >= self.until:
            if self.counts:
                self.report()
                self.counts.clear()
            return
        kind = message[0]
        label = str(kind) if type(kind) is int and 1 <= kind <= 9 else "other"
        fields = set()
        if kind in (1, 4) and len(message) >= 5:
            label += ":" + self.name(message[3])
            self.walk(message[4], fields, "", 0, [128])
        elif kind == 2 and len(message) >= 4:
            self.walk(message[3], fields, "", 0, [128])
        key = label + " " + ",".join(sorted(fields))[:600]
        if key not in self.counts and len(self.counts) >= 32:
            key = "additional schemas"
        self.counts[key] += 1
        if self.counts[key] == 1:
            _LOGGER.info("TING_DIAG schema %s", key)
        if now >= self.report_at:
            self.report()
            self.report_at = now + 60

    def report(self):
        for key, count in self.counts.items():
            _LOGGER.info("TING_DIAG count=%d %s", count, key)

    @staticmethod
    def name(key):
        # Keep protocol-like identifiers only. Never print values or headers.
        if isinstance(key, str) and re.fullmatch(r"[a-zA-Z][a-zA-Z_0-9]{0,47}", key):
            if not re.search(r"token|password|secret|serial|apikey|user|station|email|auth", key, re.I):
                return key
        return "?"

    def walk(self, value, fields, path, depth, budget):
        if depth > 7 or budget[0] <= 0:
            return
        budget[0] -= 1
        if isinstance(value, bytes) and len(value) <= 65536:
            try:
                nested = msgpack.unpackb(value, raw=False, strict_map_key=False, timestamp=3)
            except (ValueError, msgpack.UnpackException, OverflowError):
                return
            self.walk(nested, fields, path, depth + 1, budget)
        elif isinstance(value, dict):
            for key, item in value.items():
                if budget[0] <= 0:
                    break
                name = self.name(key)
                child = path + name
                fields.add(child + ":" + type(item).__name__)
                if name != "?":
                    self.walk(item, fields, child + ".", depth + 1, budget)
                else:
                    budget[0] -= 1
        elif isinstance(value, (list, tuple)):
            for item in value[:32]:
                if budget[0] <= 0:
                    break
                self.walk(item, fields, path, depth + 1, budget)


QUALITY_ELEMENTS = ("frequency", "thdMin", "thdAvg", "thdMax")


def quality_records(message):
    """Decode the categorical feed only. updateGraphMulti repeats these data."""
    if (len(message) < 5 or message[0] != 1 or not isinstance(message[3], str)
            or message[3].lower() != "updategraphmulticategorical"):
        return
    args = message[4]
    if not isinstance(args, list) or not args or not isinstance(args[0], list):
        return
    for item in args[0]:
        if not isinstance(item, dict) or item.get("Category") not in QUALITY_ELEMENTS:
            continue
        kind = item["Category"]
        try:
            when = item["ObsTime"]
            if isinstance(when, str):
                when = datetime.fromisoformat(when.strip())
                if when.tzinfo is None:
                    when = when.replace(tzinfo=UTC)
            elif isinstance(when, msgpack.Timestamp):
                when = when.to_datetime()
            if not isinstance(when, datetime) or isinstance(item["Value"], bool):
                continue
            stamp = round(1000 * when.timestamp())
            value = float(item["Value"])
        except (KeyError, TypeError, ValueError, OSError, OverflowError):
            continue
        if kind == "frequency":
            if 40 <= value <= 70:
                yield stamp, "Frequency", value
        elif 0 <= value <= 1:
            yield stamp, {"thdAvg": "Thd", "thdMin": "ThdMin", "thdMax": "ThdMax"}[kind], value * 100


class SampleJoin:
    """Briefly hold voltage for independently arriving measurements, per station."""

    def __init__(self, emit):
        self.emit = emit
        self.volts = deque()
        self.metrics = OrderedDict()
        self.seen = OrderedDict()

    def observe(self, message):
        for stamp, name, value in quality_records(message):
            key = (stamp, name)
            if key in self.seen:
                continue
            self.seen[key] = None
            if len(self.seen) > 2048:
                self.seen.popitem(last=False)
            self.metrics.setdefault(stamp, {})[name] = value
            if len(self.metrics) > 128:
                self.metrics.popitem(last=False)

    def add(self, sample):
        self.volts.append((time.monotonic(), sample))

    def flush(self, *, final=False):
        cutoff = time.monotonic() - 1.0
        while self.volts and (final or self.volts[0][0] <= cutoff or len(self.volts) > 64):
            _, sample = self.volts.popleft()
            stamp = round(sample.timestamp.timestamp() * 1000)
            extra = self.metrics.pop(stamp, {})
            # Some THD windows have their own clock. Never shift a frequency
            # measurement or cross a storage bucket to associate a THD window.
            if "Thd" not in extra:
                width = BUCKET_SECONDS * 1000
                match = min((t for t, fields in self.metrics.items()
                             if "Thd" in fields and abs(t - stamp) <= 125
                             and t // width == stamp // width),
                            key=lambda t: abs(t - stamp), default=None)
                if match is not None:
                    fields = self.metrics[match]
                    for name in ("Thd", "ThdMin", "ThdMax"):
                        if name in fields:
                            extra[name] = fields.pop(name)
                    if not fields:
                        del self.metrics[match]
            sample.extras.update(extra)
            self.emit(sample)


class StreamRejected(Exception):
    pass


class VoltageStream:
    """Maintains one station's stream forever, with backoff reconnects."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        station_id: str,
        creds: Creds,
        on_sample: OnSample,
        on_status: OnStatus,
    ) -> None:
        self._session = session
        self.station_id = station_id
        self._creds = creds
        self._on_sample = on_sample
        self._on_status = on_status
        self._msg_id = 0
        self._pending = {}
        self._join = None
        self._logged_fields = False
        self._diagnostics = StreamDiagnostics()
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name=f"stream-{self.station_id}")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
            self._task = None

    def _invoke(self, method: str, args: list) -> bytes:
        self._msg_id += 1
        return protocol.encode_invocation(str(self._msg_id), method, args)

    async def _run(self) -> None:
        attempts = 0
        while True:
            delay = min(MIN_DELAY * 2**attempts, MAX_DELAY)
            got_data = False
            try:
                self._on_status(self.station_id, "connecting", None)
                got_data = await self._session_once()
                reason = "stream went silent"
            except asyncio.CancelledError:
                raise
            except StreamRejected as err:
                reason = f"subscription rejected: {err}"
                delay = REJECTED_DELAY
            except Exception as err:  # noqa: BLE001 - keep the loop alive
                reason = f"{type(err).__name__}: {err}"[:200]
            attempts = 0 if got_data else attempts + 1
            if got_data:
                delay = MIN_DELAY
            _LOGGER.warning("Stream %s down (%s); retry in %ss", self.station_id, reason, delay)
            self._on_status(self.station_id, "reconnecting", reason)
            await asyncio.sleep(delay)

    async def _session_once(self) -> bool:
        """Run one connection until it fails. Returns True if data arrived."""
        api_key, user_id = await self._creds()
        self._pending.clear()

        async def subscribe(element):
            args = [{"StationId": self.station_id, "DataElement": element}, api_key, str(user_id)]
            frame = self._invoke("InitializeStreaming", args)
            self._pending[str(self._msg_id)] = element
            await ws.send_bytes(frame)

        got_data = False
        async with self._session.ws_connect(
            SIGNALR_URL,
            headers={"Origin": "ionic://localhost", "x-wl-api-key": api_key},
            heartbeat=None,
        ) as ws:
            await ws.send_str('{"protocol":"messagepack","version":1}\x1e')
            msg = await ws.receive(timeout=10)
            if msg.type not in (aiohttp.WSMsgType.BINARY, aiohttp.WSMsgType.TEXT):
                raise SignalRProtocolError(f"handshake response {msg.type.name}")
            raw = msg.data if isinstance(msg.data, bytes) else msg.data.encode()
            header, sep, remainder = raw.partition(b"\x1e")
            if not sep:
                raise SignalRProtocolError("unterminated handshake")
            if json.loads(header or b"{}").get("error"):
                raise SignalRProtocolError("handshake failed")

            await subscribe("ComboBinaryData")
            quality_requested = False
            self._join = SampleJoin(lambda sample: self._on_sample(self.station_id, sample))
            connected_at = last = time.monotonic()
            pinger = asyncio.create_task(self._ping(ws))
            try:
                while True:
                    if remainder:
                        data, remainder = remainder, b""
                    else:
                        try:
                            msg = await ws.receive(timeout=1)
                        except TimeoutError:
                            msg = None
                        if msg is not None and msg.type in (
                            aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED,
                            aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.ERROR,
                        ):
                            raise ConnectionError("hub closed the socket")
                        data = msg.data if msg is not None and msg.type == aiohttp.WSMsgType.BINARY else b""
                    now = time.monotonic()
                    for hub_msg in protocol.decode_hub_messages(data) if data else ():
                        if self._handle(hub_msg):
                            if not got_data:
                                got_data = True
                                self._on_status(self.station_id, "live", None)
                            last = now
                        if not quality_requested and (got_data or "ComboBinaryData" not in self._pending.values()):
                            quality_requested = True
                            for element in QUALITY_ELEMENTS:
                                await subscribe(element)
                    self._join.flush()
                    if got_data and now - last > STALE_SECONDS:
                        break
                    if not got_data and now - connected_at > FIRST_DATA_GRACE:
                        break
            finally:
                pinger.cancel()
                join, self._join = self._join, None
                join.flush(final=True)
        return got_data

    def _handle(self, message: list) -> bool:
        # Diagnostics must never interrupt collection.
        with contextlib.suppress(Exception):
            self._diagnostics.observe(message)
        if self._join is not None:
            self._join.observe(message)
        sample = protocol.decode_voltage_update(message)
        if sample is not None:
            if not self._logged_fields:
                # Log the payload's key names once per connection: it is how a
                # new or renamed field (THD, frequency, the app's "hi-fi" value)
                # is identified from the container log without a capture.
                self._logged_fields = True
                _LOGGER.info("Stream %s payload fields: %s",
                             self.station_id, ", ".join(sample.fields))
            if self._join is None:
                self._on_sample(self.station_id, sample)
            else:
                self._join.add(sample)
            return True
        if protocol.completion_message(message):
            error = protocol.completion_error(message)
            element = self._pending.pop(str(message[2]), None) if len(message) > 2 else None
            if error is not None or (len(message) >= 4 and message[3] == 1):
                if element in QUALITY_ELEMENTS:
                    _LOGGER.warning("Optional subscription rejected: %s", element)
                    return False
                raise StreamRejected(error or "subscription refused")
            if element:
                _LOGGER.info("Subscription acknowledged: %s", element)
        elif message and message[0] == protocol.MSG_TYPE_CLOSE:
            raise ConnectionError(f"hub close: {protocol.close_error(message)}")
        return False

    async def _ping(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            while not ws.closed:
                await asyncio.sleep(PING_INTERVAL)
                await ws.send_bytes(protocol.encode_ping())
