"""Startup archive recovery must not delay safety or revive old charge cycles."""

import json
import threading
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

import src.monitor as monitor
import src.runtime_repository as runtime_repository
from src.adapters.minimal_event_file import append, read, sample
from src.adapters.model_owner import ModelOwner
from src.adapters.model_state_schema import TargetModelStateError
from src.application.episode_tracker import EpisodeTracker, _sample
from src.application.safety import SafetyInputs, calculate_safety, make_safety_publication
from src.domain.values import BlackoutKind
from src.monitor_config import Config
from src.virtual_ups_exporter import PollPublicationContext, VirtualUpsExporter
from tests.repository_wait import wait_idle
from tests.test_runtime_cutover import _observation as _runtime_observation
from tests.test_runtime_cutover import _Telemetry
from tests.test_safety_freshness import _observation, _snapshot


@pytest.mark.parametrize("bad_field", ["battery_voltage_v", "load_percent"])
@pytest.mark.parametrize("archive_first", [False, True])
def test_invalid_archive_prefix_uses_valid_suffix_for_next_eta(tmp_path, bad_field, archive_first):
    start = _observation("OL CHRG", battery_pct=30.0)
    invalid = replace(start, **{bad_field: None})
    valid = replace(
        start, wall_time_utc=start.wall_time_utc + timedelta(seconds=1), battery_pct=31.0
    )
    last = replace(
        start, wall_time_utc=start.wall_time_utc + timedelta(seconds=2), battery_pct=32.0
    )
    tracker = EpisodeTracker()
    tracker.restore([_sample(item) for item in (invalid, valid, last)])
    assert tracker.recharge_start() == replace(valid, monotonic_ns=0)
    assert tracker.recharge_last() == replace(last, monotonic_ns=0)
    exporter = VirtualUpsExporter(virtual_ups_path=tmp_path / "ups.dev")
    snapshot = _snapshot()
    calculation = calculate_safety(
        inputs=SafetyInputs(13.3, 20.0, BlackoutKind.ONLINE, 5), snapshot=snapshot
    )
    live = replace(
        start, wall_time_utc=start.wall_time_utc + timedelta(seconds=3), battery_pct=34.0
    )
    if archive_first:
        exporter.restore_recharge_start(tracker.recharge_start(), tracker.recharge_last())
    exporter.stage(PollPublicationContext(live, snapshot, calculation, 1.0))
    exporter.publish(make_safety_publication(live, calculation))
    if not archive_first:
        exporter.restore_recharge_start(tracker.recharge_start(), tracker.recharge_last())
        live = replace(live, wall_time_utc=live.wall_time_utc + timedelta(seconds=1))
        exporter.stage(PollPublicationContext(live, snapshot, calculation, 1.0))
        exporter.publish(make_safety_publication(live, calculation))
    expected = 44 if archive_first else 66
    assert f"battery.recharge.runtime: {expected}\n" in (tmp_path / "ups.dev").read_text()


def test_invalid_archive_tail_does_not_supply_recharge_start():
    start = _observation("OL CHRG", battery_pct=30.0)
    tracker = EpisodeTracker()
    tracker.restore([_sample(replace(start, battery_voltage_v=None))])
    assert tracker.recharge_start() is None


@pytest.mark.parametrize("invalid_ob", [False, True])
def test_monitor_failure_then_next_charge_uses_correct_baseline(tmp_path, invalid_ob):
    start = _runtime_observation("OL CHRG", 30.0)
    charged = _runtime_observation("OL CHRG", 34.0, wall_offset_sec=10)
    invalid = replace(_runtime_observation("OB", 34.0, wall_offset_sec=11), battery_voltage_v=None)
    resumed = _runtime_observation("OL CHRG", 36.0, wall_offset_sec=12)
    growth = _runtime_observation("OL CHRG", 38.0, wall_offset_sec=14)
    output = tmp_path / "ups.dev"
    exporter = VirtualUpsExporter(virtual_ups_path=output, monotonic_clock=lambda: 0)
    reads = iter(
        (start, charged, invalid if invalid_ob else ConnectionError("missing"), resumed, growth)
    )

    def read():
        value = next(reads)
        if isinstance(value, Exception):
            raise value
        return value

    from tests.test_runtime_cutover import _Model

    daemon = monitor.MonitorDaemon(
        Config(model_dir=tmp_path),
        monitor.RuntimeDependencies(Mock(read=read), _Model(), exporter, Mock()),
    )
    daemon._monotonic_clock = lambda: 0
    assert daemon._run_poll_iteration() == (True, True)
    assert daemon._run_poll_iteration() == (True, True)
    assert daemon._run_poll_iteration() == (True, False)
    assert daemon._run_poll_iteration() == (True, True)
    runtime = int(
        next(
            line.split(": ")[1]
            for line in output.read_text().splitlines()
            if line.startswith("battery.recharge.runtime:")
        )
    )
    assert (runtime == 0) is invalid_ob
    assert runtime == (0 if invalid_ob else 128)
    assert daemon._run_poll_iteration() == (True, True)
    runtime = int(
        next(
            line.split(": ")[1]
            for line in output.read_text().splitlines()
            if line.startswith("battery.recharge.runtime:")
        )
    )
    assert runtime == (62 if invalid_ob else 108)


@pytest.mark.parametrize("scenario", ["late", "early", "gap", "new_cycle", "lower", "failure"])
def test_delayed_recharge_restore_keeps_only_contiguous_cycle(
    tmp_path: Path, scenario: str
) -> None:
    output = tmp_path / "ups.dev"
    exporter = VirtualUpsExporter(virtual_ups_path=output)
    start = _observation("OL CHRG", battery_pct=30.0)
    last = replace(start, wall_time_utc=start.wall_time_utc + timedelta(seconds=9))
    first = replace(
        start,
        wall_time_utc=start.wall_time_utc + timedelta(seconds=10, microseconds=400000),
        battery_pct=34.0,
    )
    snapshot = _snapshot()
    calculation = calculate_safety(
        inputs=SafetyInputs(13.3, 20.0, BlackoutKind.ONLINE, 5), snapshot=snapshot
    )

    def publish(observation):
        exporter.stage(PollPublicationContext(observation, snapshot, calculation, 1.0))
        exporter.publish(make_safety_publication(observation, calculation))

    if scenario == "early":
        exporter.restore_recharge_start(start, last)
    publish(first)
    if scenario == "new_cycle":
        publish(replace(first, raw_status="OL", battery_pct=100.0))
        publish(replace(first, wall_time_utc=first.wall_time_utc + timedelta(seconds=1)))
    elif scenario == "lower":
        publish(replace(first, battery_pct=32.0))
    elif scenario == "failure":
        exporter.handle_poll_failure(ConnectionError("missing sample"))
    if scenario != "early":
        exporter.restore_recharge_start(
            start,
            replace(last, wall_time_utc=last.wall_time_utc - timedelta(seconds=1))
            if scenario == "gap"
            else last,
        )
    publish(
        replace(
            first,
            wall_time_utc=first.wall_time_utc + timedelta(seconds=2),
            battery_pct=32.0 if scenario == "lower" else 34.0,
        )
    )
    runtime = int(
        next(
            line.split(": ")[1]
            for line in output.read_text().splitlines()
            if line.startswith("battery.recharge.runtime:")
        )
    )
    assert (runtime > 0) == (scenario in {"late", "early"})


def _seed_model_and_outage(tmp_path: Path) -> None:
    ModelOwner.open_runtime(tmp_path / "model.json", create_if_missing=True).close()
    append(
        tmp_path / "telemetry.jsonl",
        sample("2026-08-22T00:00:00Z", 13.0, 70.0, 600.0, 20.0, 0.0, 230.0, "OB DISCHRG"),
    )


def _assert_retained_outage(tmp_path: Path) -> None:
    rows = read(tmp_path / "telemetry.jsonl").records
    assert [row["at"] for row in rows] == [f"2026-08-22T00:00:0{i}Z" for i in range(4)]
    history = [json.loads(line) for line in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert [row["kind"] for row in history if row["kind"] in {"blackout", "self_test"}] == [
        "blackout"
    ]


def test_real_startup_publishes_while_archive_is_loading(tmp_path: Path, monkeypatch) -> None:
    _seed_model_and_outage(tmp_path)
    original_writer = runtime_repository.TelemetryJsonlWriter
    entered, release, paused, resume = (threading.Event() for _ in range(4))

    def blocked_writer(*args, **kwargs):
        entered.set()
        assert release.wait(10), "archive load was not released"
        return original_writer(*args, **kwargs)

    monkeypatch.setattr(runtime_repository, "TelemetryJsonlWriter", blocked_writer)
    monkeypatch.setattr(monitor, "NUTClient", lambda **kwargs: object())
    observations = tuple(
        _runtime_observation(
            status, 60.0 + i, monotonic_ns=(i + 1) * 1_000_000_000, wall_offset_sec=i + 1
        )
        for i, status in enumerate(("OB DISCHRG", "OB DISCHRG", "OL CHRG"))
    )
    monkeypatch.setattr(monitor, "NutTelemetry", lambda client: _Telemetry(observations))
    commands = []
    monkeypatch.setattr(monitor, "_run_quick_self_test", lambda *args: commands.append(True))
    daemon = monitor.build_daemon(Config(model_dir=tmp_path), virtual_ups_path=tmp_path / "ups.dev")
    now = [0.0]
    notifications, outputs = [], []
    daemon._monotonic_clock = lambda: now[0]
    daemon._notifier = notifications.append

    def sleep(seconds):
        now[0] += seconds
        outputs.append((tmp_path / "ups.dev").read_text())
        if now[0] == 3:
            paused.set()
            assert resume.wait(10), "daemon was not resumed"

    daemon._sleeper = sleep
    errors = []

    def control():
        try:
            assert entered.wait(3)
            assert paused.wait(3), "safety polling waited for archive loading"
            assert "ups.status: OB DISCHRG" in outputs[0]
            assert "ups.status: OL" in outputs[-1]
            assert notifications.count("READY=1") == 1
            assert notifications.count("WATCHDOG=1") == 3
            release.set()
            assert wait_idle(daemon._repository, 8), "startup observations were not retained"
            _assert_retained_outage(tmp_path)
            assert not commands
        except BaseException as error:
            errors.append(error)
        finally:
            daemon.request_stop()
            release.set()
            resume.set()

    thread = threading.Thread(target=control)
    thread.start()
    daemon.run()
    thread.join(8)
    assert not thread.is_alive()
    assert not errors


@pytest.mark.parametrize("malformed", [False, True])
def test_build_still_rejects_missing_or_invalid_model(tmp_path: Path, malformed: bool) -> None:
    if malformed:
        (tmp_path / "model.json").write_text("{}")
    with pytest.raises(TargetModelStateError):
        monitor.build_daemon(Config(model_dir=tmp_path), virtual_ups_path=tmp_path / "ups.dev")
