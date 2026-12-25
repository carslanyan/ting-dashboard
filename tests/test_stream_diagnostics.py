import logging
import os
import time

import msgpack

from app.stream import StreamDiagnostics, VoltageStream


def test_diagnostics(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    diag = StreamDiagnostics()
    diag.marker = tmp_path / "stream.trace"
    frame = [1, {"Authorization": "private"}, "id", "Quality", [
        msgpack.packb({"Power": {"Frequency": 60.123, "THD": 4.237},
                       "StationId": "private", "authToken": "private"})]]
    diag.observe(frame)
    assert not caplog.text
    diag.check_at = 0
    diag.marker.touch()
    diag.observe(frame)
    diag.observe(frame)
    diag.observe([2, {}, "id", {"Hz": 60}])
    diag.observe([6])
    assert "Power.Frequency:float" in caplog.text and "Power.THD" in caplog.text
    assert "Hz:int" in caplog.text
    assert sorted(diag.counts.values()) == [1, 1, 2]
    past = time.time() - 610
    os.utime(diag.marker, (past, past))
    diag.check_at = 0
    diag.observe(frame)
    assert not diag.counts and "count=2" in caplog.text
    for word in ("private", "StationId", "authToken", "60.123", "4.237"):
        assert word not in caplog.text


def test_other_invocations_and_later_keys(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    samples = []
    stream = VoltageStream(None, "test", None, lambda _, s: samples.append(s), None)
    stream._diagnostics.marker = tmp_path / "stream.trace"
    stream._diagnostics.marker.touch()
    assert not stream._handle([1, {}, None, "Other", [{"GridHz": 60}], []])
    for data in [{"Voltage": 120}, {"Voltage": 121, "Thd": 2.4}]:
        assert stream._handle([1, {}, None, "UpdateComboBinaryData", [data], []])
    assert "GridHz" in caplog.text and "Thd:float" in caplog.text
    assert len(samples) == 2
