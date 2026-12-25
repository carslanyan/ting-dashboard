"""Offline SignalR wire, subscription and storage checks. No Ting account needed."""
import asyncio
import tempfile
import unittest
from datetime import UTC, datetime
from unittest.mock import patch

import aiohttp
import msgpack
from aiohttp import web
from aiohttp.test_utils import TestServer

from app import protocol, stream
from app.main import Hub
from app.store import Store


def category(when, *items):
    rows = [dict(ObsTime=when, Category=name, Value=value) for name, value in items]
    return [1, {}, None, "updateGraphMultiCategorical", [rows], []]


def voltage(when):
    return [1, {}, None, "updateComboBinaryData", [{"DataTimeUtc": when, "Voltage": 120.3}], []]


class QualityStream(unittest.IsolatedAsyncioTestCase):
    def test_parse_and_dedupe(self):
        at = "2026-12-24T20:00:00.2500000Z"
        seen = []
        join = stream.SampleJoin(seen.append)
        frame = category(at, ("frequency", "60.07"), ("thdAvg", "0.0416"),
                         ("thdMax", "nan"), ("thdMin", True), ("bad", 3))
        join.observe(frame)
        join.add(protocol.decode_voltage_update(voltage(at)))
        join.observe(frame)
        join.flush(final=True)
        self.assertEqual(seen[0].extras["Frequency"], 60.07)
        self.assertAlmostEqual(seen[0].extras["Thd"], 4.16)
        self.assertNotIn("ThdMax", seen[0].extras)
        join.observe(frame)
        self.assertFalse(join.metrics)
        frame[3] = "updateGraphMulti"
        self.assertEqual(list(stream.quality_records(frame)), [])
        self.assertEqual(list(stream.quality_records(category("bad", ("frequency", "60")))), [])

    def test_sparse_thd(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder, 5)
            hub = Hub()
            join = stream.SampleJoin(lambda v: hub.on_sample("test", v, store))
            join.observe(category("2026-12-24T20:00:00.055Z", ("thdAvg", "0.03")))
            for suffix in ("00", "01", "06"):
                join.add(protocol.decode_voltage_update(voltage("2026-12-24T20:00:" + suffix + "Z")))
            join.flush(final=True)
            self.assertEqual(hub.signal["test"]["Thd"], 3)
            self.assertNotIn("Thd", hub.latest["test"].get("m", {}))
            self.assertEqual(store._db.execute("SELECT SUM(thd_n) FROM voltage").fetchone()[0], 1)
            join.add(protocol.decode_voltage_update(voltage("2026-12-24T20:01:10Z")))
            join.flush(final=True)
            self.assertNotIn("Thd", hub.signal["test"])
            store.close()

    async def test_hub_to_database(self):
        calls = []
        async def fake(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.receive()
            await ws.send_str("{}\x1e")
            for i in range(5):
                call, = protocol.decode_hub_messages(await ws.receive_bytes())
                calls.append((call[3], call[4][0]["DataElement"]))
                result = [1, ""] if i == 4 else [3, None]
                await ws.send_bytes(protocol.frame_messagepack([3, {}, call[2], *result]))
            frames = []
            for i in range(40):
                stamp = msgpack.Timestamp.from_datetime(datetime.fromtimestamp(100+i/4, UTC))
                pair = [voltage(stamp)]
                if i != 10:
                    pair.append(category(stamp, ("frequency", "60.09")))
                if i in (0, 20):
                    thd = category(stamp, ("thdAvg", "0.0416"), ("thdMin", "0.04"))
                    pair.extend([thd, thd])
                frames.extend(pair if i%2 else reversed(pair))
            await ws.send_bytes(b"".join(map(protocol.frame_messagepack, frames)))
            await ws.close()
            return ws

        async def creds():
            return "mock", 123

        app = web.Application()
        app.router.add_get("/", fake)
        with tempfile.TemporaryDirectory() as folder:
            db = Store(folder, 5)
            hub = Hub()
            async with TestServer(app) as server, aiohttp.ClientSession() as session:
                vs = stream.VoltageStream(session, "test", creds,
                    lambda st, sample: hub.on_sample(st, sample, db), hub.on_stream_status)
                with patch.object(stream, "SIGNALR_URL", str(server.make_url("/"))):
                    with self.assertRaises(ConnectionError):
                        await asyncio.wait_for(vs._session_once(), timeout=4)
            self.assertEqual(calls, [("InitializeStreaming", name) for name in
                ("ComboBinaryData", "frequency", "thdMin", "thdAvg", "thdMax")])
            db.close()
            db = Store(folder, 5)
            stats = db.history("test", since=100, until=110)["stats"]
            self.assertEqual(stats["samples"], 40)
            self.assertEqual(stats["frequency"]["samples"], 39)
            self.assertEqual(stats["frequency"]["avg"], 60.09)
            self.assertEqual(stats["thd"]["samples"], 2)
            self.assertEqual(stats["thd"]["avg"], 4.16)
            self.assertEqual(stats["thd"]["min"], 4)
            db.close()
