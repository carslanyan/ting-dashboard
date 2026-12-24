from datetime import UTC, datetime

from app import const, main
from app.protocol import VoltageData
from app.store import Store


def sample(ts):
    return VoltageData(datetime.fromtimestamp(ts, UTC), 121, 122, 120, 1,
                       extras={"Frequency": 60.04, "Thd": 4.41})


def test_silence_persist_and_resume(tmp_path):
    hub = main.Hub()
    db = Store(str(tmp_path), 5)
    for t in range(100, 171):
        hub.on_sample("A", sample(t), db)
    hub.on_sample("B", sample(170), db)
    hub.arrival["A"] -= 6
    hub.check_silence(db)
    hub.check_silence(db)
    assert not db.gaps("B")
    assert len(db.gaps("A")) == 1
    event = db.gaps("A")[0]
    assert event["first"] is None
    assert event["last"]["m"]["Thd"] == 4.41
    db.close()
    db = Store(str(tmp_path), 5)
    main.Hub().on_sample("A", sample(185.25), db)
    record = db.gaps("A", event["id"])[0]
    assert record["interval_s"] == 15.25
    assert record["first"]["m"]["Frequency"] == 60.04
    assert [p["t"] for p in record["before"]] == list(range(110, 171))
    db.prune(1)
    assert not db.gaps("A")
    db.close()


async def test_download_and_sample_jump(aiohttp_client, tmp_path, monkeypatch):
    monkeypatch.setattr(const, "DATA_DIR", str(tmp_path))
    app = main.make_app(demo=True)
    client = await aiohttp_client(app)
    hub = app["hub"]
    hub.devices.append({"serial": "X"})
    for t in (100, 104.5, 110, 111):
        hub.on_sample("X", sample(t), app["store"])
    events = await (await client.get("/api/events?station=X")).json()
    gap, = events["gaps"]
    assert gap["interval_s"] == 5.5
    assert "before" not in gap
    path = f"/api/gaps/{gap['id']}"
    resp = await client.get(path + "?station=X")
    assert resp.status == 200
    assert (await resp.json())["first"]["t"] == 110
    assert (await client.get(path + "?station=wrong")).status == 404
