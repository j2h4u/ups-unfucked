import json
import os
from types import SimpleNamespace

import pytest

from scripts import ups_rtc_watch as rtc


def test_shutdown_event_requires_trusted_current_fresh_journal_record():
    record = {
        "_SYSTEMD_UNIT": "nut-monitor.service",
        "_COMM": "upsmon",
        "_EXE": "/usr/lib/nut/upsmon",
        "_BOOT_ID": "abc",
        "__MONOTONIC_TIMESTAMP": "1000000",
        "MESSAGE": rtc.MESSAGE,
    }
    assert rtc.is_shutdown(record, "abc", 2)
    assert not rtc.is_shutdown(record, "other", 2)
    assert not rtc.is_shutdown(record, "abc", 12)
    assert not rtc.is_shutdown({**record, "_COMM": "other"}, "abc", 2)


def test_attempt_is_durable_one_shot_and_preserves_existing_alarm(tmp_path):
    wake = tmp_path / "wakealarm"
    wake.write_text("123")
    record = rtc.attempt(tmp_path, wake, "boot", 1000)
    assert record["result"] == "occupied"
    assert wake.read_text() == "123"
    assert rtc.attempt(tmp_path, wake, "boot", 1001) is None
    assert json.loads((tmp_path / "rtc-result.json").read_text()) == record
    assert (tmp_path / "rtc-result.json").stat().st_mode & 0o777 == 0o640
    assert (tmp_path / "rtc-attempted").exists()


def test_unfinished_result_is_private_and_removed_after_failure(tmp_path, monkeypatch):
    def fail_write(_record, stream):
        stream.write("partial")
        stream.flush()
        assert os.fstat(stream.fileno()).st_mode & 0o777 == 0o600
        raise OSError("simulated write failure")

    monkeypatch.setattr(rtc.json, "dump", fail_write)
    with pytest.raises(OSError, match="simulated write failure"):
        rtc.publish_result(tmp_path, {"result": "error"})
    assert list(tmp_path.iterdir()) == []


def test_arm_and_never_retry_after_failed_write(tmp_path):
    missing = tmp_path / "missing"
    assert rtc.attempt(tmp_path, missing, "boot", 1000)["result"] == "error"
    missing.write_text("")
    assert rtc.attempt(tmp_path, missing, "boot2", 1001) is None
    assert missing.read_text() == ""


def test_arm_records_readback_and_recovery_accepts_online_charging(tmp_path):
    wake = tmp_path / "wakealarm"
    wake.write_text("")
    record = rtc.attempt(tmp_path, wake, "boot", 1000)
    assert record["result"] == "armed"
    assert wake.read_text() == "1600"
    assert rtc.online("OL CHRG")
    assert not rtc.online("OL OB")


def test_recovery_requires_fresh_physical_online_publication_and_query(tmp_path, monkeypatch):
    marker = tmp_path / "rtc-attempted"
    marker.write_text("00000000-0000-0000-0000-000000000001")
    virtual = tmp_path / "virtual"
    virtual.write_text("ups.raw.status: OL\nups.safety.freshness: fresh\n")
    now = virtual.stat().st_mtime
    monkeypatch.setattr(rtc.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout="OB\n"))
    rtc.recover(tmp_path, virtual, now, "00000000-0000-0000-0000-000000000002")
    assert marker.exists()
    monkeypatch.setattr(rtc.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout="OL\n"))
    rtc.recover(tmp_path, virtual, now + 6, "00000000-0000-0000-0000-000000000002")
    assert marker.exists()
    rtc.recover(tmp_path, virtual, now, "00000000-0000-0000-0000-000000000001")
    assert marker.exists()
    rtc.recover(tmp_path, virtual, now, "00000000-0000-0000-0000-000000000002")
    assert not marker.exists()


def test_telemetry_loss_requires_current_exact_status(tmp_path):
    virtual = tmp_path / "virtual"
    virtual.write_text("ups.status: OB DISCHRG LB\nups.safety.lb_source: telemetry_loss\n")
    now = virtual.stat().st_mtime
    assert rtc.telemetry_loss(virtual, now)
    assert not rtc.telemetry_loss(virtual, now + 21)
    os.unlink(virtual)
    assert not rtc.telemetry_loss(virtual, now)
