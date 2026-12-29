import json
import logging
import sys
import types
from types import SimpleNamespace

import pytest

from scripts import ups_notifications as notifications
from scripts import ups_usb_watch
from src import monitor_config


@pytest.fixture(autouse=True)
def no_notifications(monkeypatch):
    monkeypatch.setattr(ups_usb_watch, "observe", lambda _event: None)


def timed(monkeypatch, entries):
    now = [0.0]
    monkeypatch.setattr(ups_usb_watch.time, "monotonic", lambda: now[0])

    def lines():
        for at, line in entries:
            now[0] = at
            yield line

    return lines()


def test_delay_cancels_and_resets(monkeypatch):
    events = []
    monkeypatch.setattr(ups_usb_watch, "observe", events.append)
    monkeypatch.setattr(ups_usb_watch, "snapshot", lambda: {})

    def lines():
        yield from timed(monkeypatch, [(0, "UPS_POLL_EDGE=loss"), (59.9, None)])
        assert events == []
        yield "UPS_POLL_EDGE=recovery"
        yield from timed(monkeypatch, [(65, "UPS_POLL_EDGE=loss"), (124.9, None)])
        assert events == ["recovery"]
        yield from timed(monkeypatch, [(125, None)])

    ups_usb_watch.watch(lines())
    assert events == ["recovery", "loss"]


def test_mid_boot_watcher_credits_observed_unready_time(monkeypatch, tmp_path):
    events = []
    monkeypatch.setattr(
        ups_usb_watch,
        "observe",
        lambda event: events.append((event, ups_usb_watch.time.monotonic())),
    )
    monkeypatch.setattr(ups_usb_watch, "snapshot", lambda: {})
    monkeypatch.setattr(ups_usb_watch, "VIRTUAL", tmp_path / "missing")
    monkeypatch.setattr(
        ups_usb_watch.time, "clock_gettime", lambda _: 110 + ups_usb_watch.time.monotonic()
    )

    journal = timed(monkeypatch, [(0, None), (10, None), (59.9, None), (60, None)])
    ups_usb_watch.watch(ups_usb_watch.monitored_lines(journal))
    assert events == [("loss", 60)]


def test_slow_snapshot_reads_buffered_recovery_before_tick(monkeypatch):
    now = [0.0]
    events = []
    chunks = iter([b"UPS_POLL_EDGE=loss\n", b"UPS_POLL_EDGE=recovery\n", b""])
    monkeypatch.setattr(ups_usb_watch.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ups_usb_watch.select, "select", lambda *_: ([1], [], []))
    monkeypatch.setattr(ups_usb_watch.os, "read", lambda *_: next(chunks))
    monkeypatch.setattr(ups_usb_watch, "observe", events.append)

    def snapshot():
        now[0] = 61
        return {}

    monkeypatch.setattr(ups_usb_watch, "snapshot", snapshot)
    ups_usb_watch.watch(ups_usb_watch.journal_lines(SimpleNamespace(fileno=lambda: 1)))
    assert events == ["recovery"]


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
        timed(
            monkeypatch,
            [
                (0, "Safety poll unavailable: a"),
                (60, None),
                (61, "Safety poll ready"),
                (62, "Safety poll unavailable: b"),
                (122, None),
            ],
        )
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


def test_explicit_edge_takes_precedence_over_legacy_text():
    assert ups_usb_watch.edge("WARNING - UPS_POLL_EDGE=loss renamed Safety poll ready") == "loss"
    assert (
        ups_usb_watch.edge("INFO - UPS_POLL_EDGE=recovery renamed Safety poll unavailable: x")
        == "recovery"
    )
    assert ups_usb_watch.edge("UPS_POLL_EDGE=loss renamed") == "loss"


@pytest.mark.parametrize("journal", [True, False])
def test_configured_logging_formats_edge_for_journal_cat(monkeypatch, capsys, journal):
    lines = []

    class JournalHandler(logging.Handler):
        def __init__(self, **_kwargs):
            super().__init__()

        def emit(self, record):
            lines.append(self.format(record))

    systemd = types.ModuleType("systemd")
    module = types.ModuleType("systemd.journal")
    if journal:
        monkeypatch.setattr(module, "JournalHandler", JournalHandler, raising=False)
    monkeypatch.setitem(sys.modules, "systemd", systemd)
    monkeypatch.setitem(sys.modules, "systemd.journal", module)
    monkeypatch.setattr(monitor_config.logger, "handlers", [])
    monitor_config.configure_logging()
    monitor_config.logger.warning("UPS_POLL_EDGE=loss Safety poll unavailable: %s", "error")
    monitor_config.logger.info("UPS_POLL_EDGE=recovery Safety poll ready")
    if not journal:
        lines = capsys.readouterr().err.splitlines()
    assert [ups_usb_watch.edge(line) for line in lines] == ["loss", "recovery"]


def test_failed_initial_loss_is_not_retried_on_duplicate_or_idle(monkeypatch, capsys):
    events = []
    monkeypatch.setattr(ups_usb_watch, "observe", lambda event: events.append(event) or False)
    monkeypatch.setattr(ups_usb_watch, "snapshot", lambda: {})
    ups_usb_watch.watch(
        timed(
            monkeypatch,
            [
                (0, "UPS_POLL_EDGE=loss changed"),
                (59, "UPS_POLL_EDGE=loss changed"),
                (60, None),
                (61, None),
            ],
        )
    )
    assert events == ["loss"]
    assert json.loads(capsys.readouterr().out)["event"] == "loss"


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
        timed(
            monkeypatch,
            [
                (0, "Safety poll unavailable: a"),
                (60, None),
                (61, "Safety poll ready"),
                (62, "Safety poll unavailable: b"),
                (122, None),
            ],
        )
    )
    assert len(sent) == 2
    assert sent[0][4] != sent[1][4]
    assert [json.loads(line)["event"] for line in capsys.readouterr().out.splitlines()] == [
        "loss",
        "recovery",
        "loss",
    ]


@pytest.mark.parametrize("publication", ["", "stale", "synthetic"])
def test_boot_without_monitoring_alerts_once(monkeypatch, tmp_path, publication):
    path = tmp_path / "virtual.dev"
    if publication:
        path.write_text(
            "ups.safety.freshness: " + ("fresh" if publication == "stale" else publication)
        )
        if publication == "stale":
            ups_usb_watch.os.utime(path, (1, 1))
    monkeypatch.setattr(ups_usb_watch, "VIRTUAL", path)
    monkeypatch.setattr(ups_usb_watch, "snapshot", lambda: {})
    events = []
    monkeypatch.setattr(ups_usb_watch, "observe", events.append)
    monkeypatch.setattr(
        ups_usb_watch.time, "clock_gettime", lambda _: 119 + ups_usb_watch.time.monotonic()
    )

    journal = timed(
        monkeypatch,
        [
            (0, None),
            (120, None),
            (121, "UPS_POLL_EDGE=loss"),
            (122, "UPS_POLL_EDGE=recovery"),
            (123, "UPS_POLL_EDGE=loss"),
            (183, None),
        ],
    )
    ups_usb_watch.watch(ups_usb_watch.monitored_lines(journal))
    assert events == ["loss", "recovery", "loss"]


def test_late_restarts_deduplicate_until_recovery(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("UPS_NOTIFICATIONS", "1")
    monkeypatch.setattr(notifications, "STATE_DIR", tmp_path)
    boot = tmp_path / "boot"
    boot.write_text("boot")
    monkeypatch.setattr(notifications, "BOOT_ID", boot)
    monkeypatch.setattr(ups_usb_watch, "VIRTUAL", tmp_path / "missing")
    monkeypatch.setattr(ups_usb_watch.time, "clock_gettime", lambda _: 300)
    monkeypatch.setattr(ups_usb_watch, "observe", notifications.observe)
    monkeypatch.setattr(ups_usb_watch, "snapshot", lambda: {"device": "missing"})
    sent = []
    monkeypatch.setattr(
        notifications.subprocess, "Popen", lambda command, **_: sent.append(command)
    )

    ups_usb_watch.watch(ups_usb_watch.monitored_lines(timed(monkeypatch, [(0, None), (60, None)])))
    ups_usb_watch.watch(ups_usb_watch.monitored_lines(timed(monkeypatch, [(0, None), (60, None)])))
    assert len(sent) == 1
    ups_usb_watch.watch(
        ups_usb_watch.monitored_lines(
            timed(
                monkeypatch,
                [
                    (0, None),
                    (60, None),
                    (61, "UPS_POLL_EDGE=recovery"),
                    (62, "UPS_POLL_EDGE=loss"),
                    (122, None),
                ],
            )
        )
    )
    assert len(sent) == 2
    assert sent[0][4] != sent[1][4]
    records = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [record["event"] for record in records] == ["loss", "loss", "loss", "recovery", "loss"]
    assert all(
        record["snapshot"] == {"device": "missing"}
        for record in records
        if record["event"] == "loss"
    )


def test_slow_boot_and_late_watcher_do_not_send_false_loss(monkeypatch, tmp_path):
    path = tmp_path / "virtual.dev"
    path.write_text("ups.safety.freshness: fresh\n")
    monkeypatch.setattr(ups_usb_watch, "VIRTUAL", path)
    uptime = iter([30, 120, 300])
    monkeypatch.setattr(ups_usb_watch.time, "clock_gettime", lambda _: next(uptime))
    events = []
    monkeypatch.setattr(ups_usb_watch, "observe", events.append)
    lines = iter(["UPS_POLL_EDGE=loss", "UPS_POLL_EDGE=recovery", None, None])
    ups_usb_watch.watch(ups_usb_watch.monitored_lines(lines))
    ups_usb_watch.watch(ups_usb_watch.monitored_lines(iter([None])))
    assert events == ["recovery", "recovery"]


def test_early_loss_after_missed_ready_is_delayed(monkeypatch, tmp_path):
    path = tmp_path / "virtual.dev"
    path.write_text("ups.safety.freshness: fresh\n")
    monkeypatch.setattr(ups_usb_watch, "VIRTUAL", path)
    monkeypatch.setattr(ups_usb_watch.time, "clock_gettime", lambda _: 30)
    monkeypatch.setattr(ups_usb_watch, "snapshot", lambda: {})
    events = []
    monkeypatch.setattr(ups_usb_watch, "observe", events.append)
    ups_usb_watch.watch(
        ups_usb_watch.monitored_lines(
            timed(monkeypatch, [(0, None), (1, "UPS_POLL_EDGE=loss"), (61, None)])
        )
    )
    assert events == ["recovery", "loss"]


@pytest.mark.parametrize("bad", [[], ["ups.safety.freshness: synthetic"]])
def test_silent_loss_recovery_and_next_incident(monkeypatch, tmp_path, capsys, bad):
    path = tmp_path / "virtual.dev"
    path.write_text("sample")
    monkeypatch.setattr(ups_usb_watch, "VIRTUAL", path)
    monkeypatch.setattr(ups_usb_watch.time, "clock_gettime", lambda _: 300)
    monkeypatch.setattr(ups_usb_watch, "snapshot", lambda: {})
    events = []
    monkeypatch.setattr(ups_usb_watch, "observe", events.append)
    fresh = ["ups.safety.freshness: fresh"]
    publications = iter([fresh, bad, bad, bad, fresh, fresh, bad, bad])
    monkeypatch.setattr(ups_usb_watch, "read_publication", lambda *_: next(publications))
    journal = timed(
        monkeypatch,
        [
            (0, None),
            (1, None),
            (60, None),
            (61, None),
            (62, None),
            (63, None),
            (64, None),
            (124, None),
        ],
    )
    ups_usb_watch.watch(ups_usb_watch.monitored_lines(journal))
    assert events == ["recovery", "loss", "recovery", "loss"]
    records = [json.loads(line)["event"] for line in capsys.readouterr().out.splitlines()]
    assert records == ["loss", "recovery", "loss"]


def test_journal_loss_requires_new_publication_for_recovery(monkeypatch, tmp_path):
    path = tmp_path / "virtual.dev"
    path.write_text("ups.safety.freshness: fresh\n")
    monkeypatch.setattr(ups_usb_watch, "VIRTUAL", path)
    monkeypatch.setattr(ups_usb_watch.time, "clock_gettime", lambda _: 300)
    monkeypatch.setattr(ups_usb_watch, "snapshot", lambda: {})
    events = []
    monkeypatch.setattr(ups_usb_watch, "observe", events.append)

    def journal():
        yield from timed(monkeypatch, [(0, None), (1, "UPS_POLL_EDGE=loss"), (61, None)])
        assert events == ["recovery", "loss"]
        replacement = tmp_path / "replacement"
        replacement.write_text("ups.safety.freshness: fresh\n")
        replacement.replace(path)
        yield from timed(monkeypatch, [(62, None), (63, None)])

    ups_usb_watch.watch(ups_usb_watch.monitored_lines(journal()))
    assert events == ["recovery", "loss", "recovery"]


def test_retry_tick_under_continuous_unrelated_journal_traffic(monkeypatch):
    clock = iter(range(100))
    monkeypatch.setattr(ups_usb_watch.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(ups_usb_watch.select, "select", lambda *_: ([1], [], []))
    monkeypatch.setattr(ups_usb_watch.os, "read", lambda *_: b"unrelated\n")
    stream = SimpleNamespace(fileno=lambda: 1)
    lines = ups_usb_watch.journal_lines(stream)
    assert next(lines) == "unrelated"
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
