import json
import os
from types import SimpleNamespace

import pytest

from scripts import ups_rtc_watch as rtc
from src.virtual_ups_exporter import _fail_safe_payload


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


def test_watcher_accepts_real_synthetic_exporter_payload(tmp_path):
    virtual = tmp_path / "virtual"
    virtual.write_text(_fail_safe_payload("connection failed"))
    assert rtc.telemetry_loss(virtual, virtual.stat().st_mtime)


def test_invalid_marker_fails_closed_and_is_visible(tmp_path, capsys):
    marker = tmp_path / "rtc-attempted"
    marker.write_text("invalid")
    rtc.recover(tmp_path, tmp_path / "virtual", 0, "00000000-0000-0000-0000-000000000002")
    assert marker.exists()
    assert "invalid attempt marker" in capsys.readouterr().out


def test_recovery_deadline_runs_under_continuous_journal_traffic(tmp_path, monkeypatch):
    boot = tmp_path / "boot"
    boot.write_text("00000000-0000-0000-0000-000000000002")
    wake = tmp_path / "wake"
    wake.write_text("")
    virtual = tmp_path / "virtual"
    virtual.write_text("ups.raw.status: OL\nups.safety.freshness: fresh\n")
    first_boot = "00000000-0000-0000-0000-000000000001"
    assert rtc.attempt(tmp_path, wake, first_boot, 1000)["result"] == "armed"
    assert rtc.attempt(tmp_path, wake, first_boot, 1001) is None
    wake.write_text("")
    monkeypatch.setattr(rtc, "BOOT", boot)
    monkeypatch.setattr(rtc, "STATE", tmp_path)
    monkeypatch.setattr(rtc, "VIRTUAL", virtual)
    monkeypatch.setattr(rtc, "report_boot", lambda *_: None)
    monkeypatch.setattr(rtc.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout="OL"))
    ticks = iter(range(100))
    monkeypatch.setattr(rtc.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(rtc.select, "select", lambda *_: ([1], [], []))
    read = rtc.os.read
    monkeypatch.setattr(rtc.os, "read", lambda fd, size: b"{}\n" if fd == 1 else read(fd, size))

    class Process:
        stdout = SimpleNamespace(fileno=lambda: 1)
        returncode = 0
        count = 0

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def poll(self):
            self.count += 1
            return None if self.count <= 12 else 0

    monkeypatch.setattr(rtc.subprocess, "Popen", lambda *_args, **_kwargs: Process())
    rtc.main()
    assert not (tmp_path / "rtc-attempted").exists()
    assert rtc.attempt(tmp_path, wake, boot.read_text(), 1002)["result"] == "armed"
    assert rtc.attempt(tmp_path, wake, boot.read_text(), 1003) is None


def test_bad_journal_records_do_not_block_following_shutdown(tmp_path, monkeypatch):
    boot = "00000000-0000-0000-0000-000000000001"
    boot_file = tmp_path / "boot"
    boot_file.write_text(boot)
    virtual = tmp_path / "virtual"
    virtual.write_text("ups.safety.lb_source: telemetry_loss\nups.status: OB DISCHRG LB\n")
    wake = tmp_path / "wake"
    wake.write_text("")
    shutdown = {
        "_SYSTEMD_UNIT": "nut-monitor.service",
        "_COMM": "upsmon",
        "_EXE": "/usr/lib/nut/upsmon",
        "MESSAGE": rtc.MESSAGE,
        "_BOOT_ID": boot.replace("-", ""),
        "__MONOTONIC_TIMESTAMP": "1000000",
    }
    monkeypatch.setattr(rtc, "BOOT", boot_file)
    monkeypatch.setattr(rtc, "STATE", tmp_path)
    monkeypatch.setattr(rtc, "VIRTUAL", virtual)
    monkeypatch.setattr(rtc, "WAKE", wake)
    monkeypatch.setattr(rtc.time, "monotonic", lambda: 1)
    monkeypatch.setattr(rtc.select, "select", lambda *_: ([1], [], []))
    read = rtc.os.read
    data = b"null\n" + json.dumps({**shutdown, "__MONOTONIC_TIMESTAMP": None}).encode()
    data += b"\n" + json.dumps(shutdown).encode() + b"\n"
    monkeypatch.setattr(rtc.os, "read", lambda fd, size: data if fd == 1 else read(fd, size))

    class Process:
        stdout = SimpleNamespace(fileno=lambda: 1)
        returncode = 0
        cycles = iter([None, 0])

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def poll(self):
            return next(self.cycles)

    monkeypatch.setattr(rtc.subprocess, "Popen", lambda *_args, **_kwargs: Process())
    rtc.main()
    assert json.loads((tmp_path / "rtc-result.json").read_text())["result"] == "armed"
