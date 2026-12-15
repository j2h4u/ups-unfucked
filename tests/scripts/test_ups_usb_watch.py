import json
from types import SimpleNamespace

import pytest

from scripts import ups_notifications as notifications
from scripts import ups_usb_watch


@pytest.fixture(autouse=True)
def no_notifications(monkeypatch):
    monkeypatch.setattr(ups_usb_watch, "observe", lambda _event: None)


def test_outages_capture_once_and_recover(monkeypatch, capsys):
    monkeypatch.setattr(ups_usb_watch, "snapshot", lambda: {"device": "present"})
    ups_usb_watch.watch(
        [
            "Safety poll recovered",
            "Safety poll unavailable: private error",
            "Safety poll unavailable: repeated error",
            "Safety poll recovered",
            "Safety poll recovered",
            "Safety poll unavailable: another error",
        ]
    )
    output = capsys.readouterr().out
    records = [json.loads(line) for line in output.splitlines()]
    assert [record["event"] for record in records] == ["loss", "recovery", "loss"]
    assert records[0]["snapshot"] == records[2]["snapshot"] == {"device": "present"}
    assert all(record["timestamp"].endswith("+00:00") for record in records)
    assert "error" not in output


def test_snapshot_failure_does_not_stop_following_episodes(monkeypatch, capsys):
    def fail():
        raise RuntimeError("sensitive detail")

    monkeypatch.setattr(ups_usb_watch, "snapshot", fail)
    ups_usb_watch.watch(
        ["Safety poll unavailable: x", "Safety poll recovered", "Safety poll unavailable: x"]
    )
    output = capsys.readouterr().out
    records = [json.loads(line) for line in output.splitlines()]
    assert [record["event"] for record in records] == ["loss", "recovery", "loss"]
    assert records[0]["snapshot_error"] is records[2]["snapshot_error"] is True
    assert "sensitive detail" not in output


def test_monitor_restart_ready_closes_active_loss(monkeypatch, capsys):
    monkeypatch.setattr(ups_usb_watch, "snapshot", lambda: {})
    ups_usb_watch.watch(
        ["Safety poll unavailable: x", "Safety poll ready", "Safety poll unavailable: x"]
    )
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [record["event"] for record in records] == ["loss", "recovery", "loss"]


def test_ready_after_watcher_restart_clears_saved_loss(monkeypatch):
    events = []
    monkeypatch.setattr(ups_usb_watch, "observe", events.append)
    ups_usb_watch.watch(["Safety poll ready"])
    assert events == ["recovery"]


def test_failed_release_retries_and_preserves_next_loss(monkeypatch, capsys):
    events = []
    attempts = iter([False, False, True])

    def observe(event):
        events.append(event)
        return next(attempts) if event == "recovery" else True

    monkeypatch.setattr(ups_usb_watch, "observe", observe)
    monkeypatch.setattr(ups_usb_watch, "snapshot", lambda: {})
    ups_usb_watch.watch(
        ["Safety poll unavailable: a", "Safety poll ready", "Safety poll unavailable: b", None]
    )
    assert events == ["loss", "recovery", "recovery", "recovery", "loss"]
    assert [json.loads(line)["event"] for line in capsys.readouterr().out.splitlines()] == [
        "loss",
        "recovery",
        "loss",
    ]


def test_ambiguous_line_is_not_an_edge(monkeypatch, capsys):
    events = []
    monkeypatch.setattr(ups_usb_watch, "observe", events.append)
    ups_usb_watch.watch(["Safety poll ready Safety poll unavailable: x"])
    assert not events
    assert not capsys.readouterr().out


def test_real_reservation_recovers_after_write_failure(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("UPS_NOTIFICATIONS", "1")
    monkeypatch.setattr(notifications, "STATE_DIR", tmp_path)
    boot = tmp_path / "boot"
    boot.write_text("boot")
    monkeypatch.setattr(notifications, "BOOT_ID", boot)
    monkeypatch.setattr(ups_usb_watch, "observe", notifications.observe)
    monkeypatch.setattr(ups_usb_watch, "snapshot", lambda: {})
    sent = []
    monkeypatch.setattr(
        notifications.subprocess, "Popen", lambda command, **_: sent.append(command)
    )
    replace = notifications.os.replace
    failures = iter([False, True, True, False, False])

    def flaky_replace(*args):
        if next(failures):
            raise OSError("failed")
        replace(*args)

    monkeypatch.setattr(notifications.os, "replace", flaky_replace)
    ups_usb_watch.watch(
        ["Safety poll unavailable: a", "Safety poll ready", "Safety poll unavailable: b", None]
    )
    assert len(sent) == 2
    assert sent[0][4] != sent[1][4]
    assert [json.loads(line)["event"] for line in capsys.readouterr().out.splitlines()] == [
        "loss",
        "recovery",
        "loss",
    ]


def test_retry_tick_under_continuous_unrelated_journal_traffic(monkeypatch):
    clock = iter(range(100))
    monkeypatch.setattr(ups_usb_watch.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(ups_usb_watch.select, "select", lambda *_: ([1], [], []))
    monkeypatch.setattr(ups_usb_watch.os, "read", lambda *_: b"unrelated\n")
    stream = SimpleNamespace(fileno=lambda: 1)
    lines = ups_usb_watch.journal_lines(stream)
    assert None in [next(lines) for _ in range(10)]


def test_invalid_notification_state_does_not_hide_loss(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("UPS_NOTIFICATIONS", "1")
    monkeypatch.setattr(notifications, "STATE_DIR", tmp_path)
    monkeypatch.setattr(ups_usb_watch, "observe", notifications.observe)
    monkeypatch.setattr(ups_usb_watch, "snapshot", lambda: {})
    (tmp_path / "notifications.json").write_text("null")
    ups_usb_watch.watch(["Safety poll ready", "Safety poll unavailable: failure"])
    captured = capsys.readouterr()
    assert json.loads(captured.out)["event"] == "loss"
    assert "state unavailable" in captured.err
