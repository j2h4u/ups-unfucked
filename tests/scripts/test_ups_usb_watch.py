import json

import pytest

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
