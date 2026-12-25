"""SQLite persistence: bucketed voltage, hazard-status changes, notifications."""

from __future__ import annotations

import json
import math
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS voltage (
    station TEXT NOT NULL,
    ts INTEGER NOT NULL,          -- bucket start, unix seconds
    n INTEGER NOT NULL,
    v_avg REAL NOT NULL,
    v_min REAL NOT NULL,
    v_max REAL NOT NULL,
    hi_max REAL NOT NULL,
    lo_min REAL NOT NULL,
    peak_avg REAL NOT NULL DEFAULT 0,
    peak_max REAL NOT NULL DEFAULT 0,
    PRIMARY KEY (station, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS status_log (
    station TEXT NOT NULL,
    ts INTEGER NOT NULL,
    data TEXT NOT NULL,
    PRIMARY KEY (station, ts)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS sample_gaps (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    station TEXT NOT NULL,
    last_ts REAL NOT NULL,
    first_ts REAL,
    samples TEXT NOT NULL,
    first_sample TEXT,
    UNIQUE(station, last_ts)
);
CREATE TABLE IF NOT EXISTS notifications (
    id TEXT PRIMARY KEY,
    time TEXT,
    data TEXT NOT NULL
);
"""

# Coarsest-first so the chart never returns more than ~MAX_POINTS points.
MAX_POINTS = 720


class Metric:
    """Missing readings contribute neither a zero nor a sample."""

    def __init__(self):
        self.n = 0
        self.total = 0.0
        self.low = self.high = None

    def add(self, value):
        if type(value) not in (float, int) or not math.isfinite(value):
            return
        self.low = value if not self.n else min(value, self.low)
        self.high = value if not self.n else max(value, self.high)
        self.total += value
        self.n += 1

    def values(self):
        return self.n, self.total, self.low, self.high


def quality(row, start):
    result = {}
    for name in ("thd", "frequency"):
        n, total, low, high = row[start:start + 4]
        result[name] = None if not n else {
            "samples": n, "avg": round(total / n, 4), "min": low, "max": high
        }
        start += 4
    return result


QUALITY_SQL = """
    SUM(thd_n), SUM(thd_total), MIN(thd_min), MAX(thd_max),
    SUM(frequency_n), SUM(frequency_total), MIN(frequency_min), MAX(frequency_max)
"""


class Bucket:
    __slots__ = ("ts", "n", "total", "vmin", "vmax", "hi", "lo", "peak_total", "peak_max", "thd", "frequency")

    def __init__(self, ts: int) -> None:
        self.ts, self.n, self.total = ts, 0, 0.0
        self.vmin = self.lo = float("inf")
        self.vmax = self.hi = float("-inf")
        self.thd, self.frequency = Metric(), Metric()
        self.peak_total = self.peak_max = 0.0

    def add(self, v: float, hi: float, lo: float, peak: float) -> None:
        self.n += 1
        self.total += v
        self.vmin = min(self.vmin, v)
        self.vmax = max(self.vmax, v)
        self.hi = max(self.hi, hi)
        self.lo = min(self.lo, lo)
        self.peak_total += peak
        self.peak_max = max(self.peak_max, peak)


class Store:
    def __init__(self, data_dir: str, bucket_seconds: int) -> None:
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(
            Path(data_dir) / "ting.db", check_same_thread=False, isolation_level=None
        )
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(SCHEMA)
        # Older databases predate the hi-fi history columns.
        columns = {row[1] for row in self._db.execute("PRAGMA table_info(voltage)")}
        for name in ("peak_avg", "peak_max"):
            if name not in columns:
                self._db.execute(f"ALTER TABLE voltage ADD COLUMN {name} REAL NOT NULL DEFAULT 0")
        # Also upgrades existing databases. No synthetic backfill.
        for metric in ("thd", "frequency"):
            for suffix, definition in (("n", "INTEGER NOT NULL DEFAULT 0"),
                                       ("total", "REAL NOT NULL DEFAULT 0"),
                                       ("min", "REAL"), ("max", "REAL")):
                name = f"{metric}_{suffix}"
                if name not in columns:
                    self._db.execute(f"ALTER TABLE voltage ADD COLUMN {name} {definition}")
        self._lock = threading.Lock()
        self.bucket_seconds = bucket_seconds
        self._open: dict[str, Bucket] = {}
        self._last_status: dict[str, str] = {}

    # --- voltage -----------------------------------------------------
    def add_sample(
        self, station: str, ts: float, v: float, hi: float, lo: float, peak: float = 0.0,
        *, signal: dict[str, float] | None = None,
    ) -> None:
        start = int(ts) - int(ts) % self.bucket_seconds
        bucket = self._open.get(station)
        if bucket is not None and bucket.ts != start:
            self._flush(station, bucket)
            bucket = None
        if bucket is None:
            bucket = self._open[station] = Bucket(start)
        bucket.add(v, hi, lo, peak)
        if signal:
            fields = {k.lower(): value for k, value in signal.items()}
            avg = fields.get("thd")
            if type(avg) in (int, float) and math.isfinite(avg):
                bucket.thd.add(avg)
                # The reported interval bounds are not additional observations.
                for key, fn, attr in (("thdmin", min, "low"), ("thdmax", max, "high")):
                    bound = fields.get(key)
                    if type(bound) in (float, int) and math.isfinite(bound):
                        setattr(bucket.thd, attr, fn(getattr(bucket.thd, attr), bound))
            for key in ("frequency", "linefrequency", "frequencyhz"):
                if key in fields:
                    bucket.frequency.add(fields[key])
                    break

    def _flush(self, station: str, b: Bucket) -> None:
        if not b.n:
            return
        with self._lock:
            self._db.execute(
                # Merge partial buckets across restarts and late arrivals.
                """
                INSERT INTO voltage (
                    station, ts, n, v_avg, v_min, v_max, hi_max, lo_min, peak_avg, peak_max,
                    thd_n, thd_total, thd_min, thd_max,
                    frequency_n, frequency_total, frequency_min, frequency_max
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(station,ts) DO UPDATE SET
                    n=n+excluded.n,
                    v_avg=(v_avg*n+excluded.v_avg*excluded.n)/(n+excluded.n),
                    v_min=min(v_min,excluded.v_min), v_max=max(v_max,excluded.v_max),
                    hi_max=max(hi_max,excluded.hi_max), lo_min=min(lo_min,excluded.lo_min),
                    peak_avg=(peak_avg*n+excluded.peak_avg*excluded.n)/(n+excluded.n),
                    peak_max=max(peak_max,excluded.peak_max),
                    thd_n=thd_n+excluded.thd_n, thd_total=thd_total+excluded.thd_total,
                    thd_min=coalesce(min(thd_min,excluded.thd_min),thd_min,excluded.thd_min),
                    thd_max=coalesce(max(thd_max,excluded.thd_max),thd_max,excluded.thd_max),
                    frequency_n=frequency_n+excluded.frequency_n,
                    frequency_total=frequency_total+excluded.frequency_total,
                    frequency_min=coalesce(min(frequency_min,excluded.frequency_min),frequency_min,excluded.frequency_min),
                    frequency_max=coalesce(max(frequency_max,excluded.frequency_max),frequency_max,excluded.frequency_max)
                """,
                (station, b.ts, b.n, b.total / b.n, b.vmin, b.vmax, b.hi, b.lo,
                 b.peak_total / b.n, b.peak_max, *b.thd.values(), *b.frequency.values()),
            )

    def flush_all(self) -> None:
        for station, bucket in list(self._open.items()):
            self._flush(station, bucket)
        self._open.clear()

    def history(
        self,
        station: str,
        seconds: int | None = None,
        *,
        since: int | None = None,
        until: int | None = None,
    ) -> dict[str, Any]:
        now = int(time.time())
        if since is not None and until is not None:
            since = int(since)
            until = int(until)
            span = max(1, until - since)
        else:
            span = max(1, int(seconds or 0))
            until = now
            since = now - span
        b = self.bucket_seconds
        step = max(b, -(-span // MAX_POINTS))
        step = -(-step // b) * b  # round up to a whole number of buckets
        with self._lock:
            rows = self._db.execute(
                f"""
                SELECT (ts / ?) * ? AS t,
                       SUM(v_avg * n) / SUM(n), MIN(v_min), MAX(v_max),
                       MAX(hi_max), MIN(lo_min), SUM(peak_avg * n) / SUM(n),
                       MAX(peak_max), SUM(n), {QUALITY_SQL}
                FROM voltage WHERE station = ? AND ts >= ? AND ts <= ?
                GROUP BY t ORDER BY t
                """,
                (step, step, station, since, until),
            ).fetchall()
            stats = self._db.execute(
                "SELECT SUM(v_avg*n)/SUM(n), MIN(v_min), MAX(v_max), MAX(hi_max),"
                f" MIN(lo_min), SUM(n), COUNT(*), {QUALITY_SQL} FROM voltage WHERE station=? AND ts>=? AND ts<=?",
                (station, since, until),
            ).fetchone()
        return {
            "step": step,
            "since": since,
            "until": until,
            "points": [
                {"t": r[0], "avg": round(r[1], 2), "min": round(r[2], 2),
                 "max": round(r[3], 2), "hi": round(r[4], 2), "lo": round(r[5], 2),
                 "peak": round(r[6], 2), "peak_hi": round(r[7], 2), **quality(r, 9)}
                for r in rows
            ],
            "stats": None if not stats or stats[5] is None else {
                "avg": round(stats[0], 2), "min": round(stats[1], 2),
                "max": round(stats[2], 2), "peak_hi": round(stats[3], 2),
                "trough_lo": round(stats[4], 2), "samples": stats[5],
                **quality(stats, 7),
                "coverage": round(min(1.0, stats[6] * self.bucket_seconds / span), 3),
            },
        }

    # --- status ------------------------------------------------------
    def log_status(self, station: str, data: dict[str, Any]) -> bool:
        """Record a status snapshot only when it changed. Returns True if logged."""
        key = json.dumps(data, sort_keys=True)
        if self._last_status.get(station) is None:
            with self._lock:
                row = self._db.execute(
                    "SELECT data FROM status_log WHERE station=? ORDER BY ts DESC LIMIT 1",
                    (station,),
                ).fetchone()
            if row:
                self._last_status[station] = row[0]
        if self._last_status.get(station) == key:
            return False
        self._last_status[station] = key
        with self._lock:
            self._db.execute(
                "INSERT OR REPLACE INTO status_log VALUES (?,?,?)",
                (station, int(time.time()), key),
            )
        return True

    def status_changes(self, station: str, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT ts, data FROM status_log WHERE station=? ORDER BY ts DESC LIMIT ?",
                (station, limit),
            ).fetchall()
        return [{"ts": ts, **json.loads(data)} for ts, data in rows]

    # --- notifications -----------------------------------------------
    def upsert_notifications(self, items: list[dict[str, Any]]) -> None:
        with self._lock:
            self._db.executemany(
                "INSERT OR REPLACE INTO notifications VALUES (?,?,?)",
                [
                    (str(n["id"]), n.get("time"), json.dumps(n))
                    for n in items
                    if n.get("id") is not None
                ],
            )

    def notifications(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT data FROM notifications ORDER BY time DESC LIMIT ?", (limit,)
            ).fetchall()
        return [json.loads(r[0]) for r in rows]

    def begin_gap(self, station, samples):
        """Write once per interruption, even if the watchdog ticks repeatedly."""
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO sample_gaps(station,last_ts,samples) VALUES (?,?,?)",
                (station, samples[-1]["t"], json.dumps(samples)),
            )

    def resume_gap(self, station, point):
        with self._lock:
            self._db.execute(
                "UPDATE sample_gaps SET first_ts=?, first_sample=? "
                "WHERE station=? AND first_ts IS NULL AND last_ts < ?",
                (point["t"], json.dumps(point), station, point["t"]),
            )

    def gaps(self, station, event_id=None):
        sql = ("SELECT id,last_ts,first_ts,samples,first_sample FROM sample_gaps "
               "WHERE station=? ")
        with self._lock:
            if event_id is None:
                rows = self._db.execute(sql + "ORDER BY last_ts DESC LIMIT 20", (station,)).fetchall()
            else:
                rows = self._db.execute(sql + "AND id=?", (station, event_id)).fetchall()
        result = []
        for ident, last, first, raw, resumed in rows:
            samples = json.loads(raw)
            item = dict(id=ident, last=samples[-1], first=json.loads(resumed) if resumed else None,
                        interval_s=round(first - last, 3) if first is not None else None)
            if event_id is not None:
                item["before"] = samples
            result.append(item)
        return result

    # --- maintenance -------------------------------------------------
    def prune(self, retention_days: int) -> int:
        cutoff = int(time.time()) - retention_days * 86400
        with self._lock:
            self._db.execute("DELETE FROM sample_gaps WHERE last_ts < ?", (cutoff,))
            cur = self._db.execute("DELETE FROM voltage WHERE ts < ?", (cutoff,))
        return cur.rowcount

    def close(self) -> None:
        self.flush_all()
        self._db.close()
