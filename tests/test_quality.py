import sqlite3
from datetime import UTC, datetime


from app.main import Hub
from app.protocol import VoltageData
from app.store import SCHEMA, Store


def test_missing_aliases_and_weighted_downsampling(tmp_path):
    db = Store(str(tmp_path), 5)
    hub = Hub()
    for t, extra in [(100, {"THD": 0, "FrequencyHz": 59.9}),
                     (101, {"Thd": 3, "LineFrequency": 60.1}),
                     (102, {"Frequency": 60}),
                     (105, {"Thd": 6, "Frequency": float("nan")}),
                     (110, {})]:
        sample = VoltageData(datetime.fromtimestamp(t, UTC), 120, 121, 119, 0, extras=extra)
        hub.on_sample("S", sample, db)
    db.add_sample("Other", 101, 120, 121, 119, signal={"Thd": 7})
    db.close()
    db = Store(str(tmp_path), 5)
    detail = db.history("S", since=100, until=115)
    assert detail["points"][1]["frequency"] is None
    assert detail["points"][2]["thd"] is None
    assert detail["stats"]["samples"] == 5
    assert detail["stats"]["thd"] == dict(samples=3, avg=3, min=0, max=6)
    assert detail["stats"]["frequency"] == dict(samples=3, avg=60, min=59.9, max=60.1)
    coarse = db.history("S", since=100, until=7300)
    assert coarse["step"] == 10
    for key in ("frequency", "thd"):
        assert coarse["points"][0][key] == detail["stats"][key]
    db.close()


def test_upgrade_and_restart_in_same_bucket(tmp_path):
    old = sqlite3.connect(tmp_path / "ting.db")
    old.executescript(SCHEMA)
    old.execute("INSERT INTO voltage VALUES ('S',100,2,120,119,121,122,118,0,0)")
    old.commit()
    old.close()
    db = Store(str(tmp_path), 5)
    history = db.history("S", since=100, until=105)
    assert history["stats"]["thd"] is history["stats"]["frequency"] is None
    assert history["stats"]["avg"] == 120
    db.add_sample("S", 103, 123, 124, 122, signal={"Thd": 4.16})
    db.close()
    db = Store(str(tmp_path), 5)
    db.add_sample("S", 104, 121, 122, 120, signal={"Frequency": 60.09})
    db.flush_all()
    stats = db.history("S", since=100, until=105)["stats"]
    assert (stats["avg"], stats["samples"]) == (121, 4)
    assert stats["thd"]["min"] == 4.16
    assert stats["frequency"]["max"] == 60.09
    db.close()


async def test_demo_history_api(aiohttp_client, tmp_path, monkeypatch):
    from app import const, main
    monkeypatch.setattr(const, "DATA_DIR", str(tmp_path))
    client = await aiohttp_client(main.make_app(demo=True))
    state = await (await client.get("/api/state")).json()
    serial = state["devices"][0]["serial"]
    data = await (await client.get(f"/api/history?station={serial}&range=24h")).json()
    for field in ("thd", "frequency"):
        assert data["stats"][field]["samples"] > 0
        point = data["points"][0][field]
        assert point["min"] <= point["avg"] <= point["max"]
