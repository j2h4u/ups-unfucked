import threading
from pathlib import Path
from unittest.mock import Mock

import pytest

import src.background_storage as background_storage
import src.monitor as monitor
import src.self_test_dispatch as self_test_dispatch
from src.adapters.telemetry_jsonl import TelemetryJsonlWriter
from src.domain.values import BlackoutKind
from tests.test_runtime_cutover import _daemon, _observation


def test_pending_command_does_not_delay_polls_or_attribute_unconfirmed_cal(
    tmp_path: Path, monkeypatch
) -> None:
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def command(_allowed) -> None:
        entered.set()
        release.wait(2)
        finished.set()

    monkeypatch.setattr(monitor, "_run_quick_self_test", command)
    monkeypatch.setattr(background_storage, "SHUTDOWN_DRAIN_SECONDS", 0.01)
    online = _observation("OL", 100.0, monotonic_ns=1_200_000_000_000)
    cal = _observation("CAL", 90.0, monotonic_ns=1_201_000_000_000)
    writer = TelemetryJsonlWriter(tmp_path)
    daemon = _daemon(tmp_path, (online, cal, online), writer)
    daemon.start()
    daemon._first_valid_observation_monotonic_ns = 0
    try:
        daemon.poll_once()
        assert entered.wait(1)
        assert writer.self_test_attempts()
        daemon.poll_once()
        assert daemon._episode_kind == BlackoutKind.BLACKOUT_REAL
        daemon.shutdown()
        assert not finished.is_set()
    finally:
        release.set()
        assert finished.wait(1)


def test_successful_command_is_attributed_after_result(tmp_path: Path, monkeypatch) -> None:
    finished = threading.Event()
    monkeypatch.setattr(monitor, "_run_quick_self_test", lambda _allowed: finished.set())
    online = _observation("OL", 100.0, monotonic_ns=1_200_000_000_000)
    cal = _observation("CAL", 90.0, monotonic_ns=1_201_000_000_000)
    daemon = _daemon(tmp_path, (online, cal), TelemetryJsonlWriter(tmp_path))
    daemon.start()
    daemon._first_valid_observation_monotonic_ns = 0
    try:
        daemon.poll_once()
        assert finished.wait(1)
        # The event inside the command precedes the result queue publication.
        result = daemon._self_test_dispatch._results.get(timeout=1)
        daemon._self_test_dispatch._results.put(result)
        daemon.poll_once()
        assert daemon._episode_kind == BlackoutKind.BLACKOUT_TEST
    finally:
        daemon.shutdown()


def test_worker_start_failure_does_not_break_safety_poll(tmp_path: Path, monkeypatch) -> None:
    def fail_start(_thread) -> None:
        raise RuntimeError("no threads")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    online = _observation("OL", 100.0, monotonic_ns=1_200_000_000_000)
    daemon = _daemon(tmp_path, (online,), TelemetryJsonlWriter(tmp_path))
    daemon.start()
    daemon._first_valid_observation_monotonic_ns = 0
    try:
        assert daemon._run_poll_iteration() == (True, True)
        assert not daemon._self_test_dispatch.in_flight
    finally:
        daemon.shutdown()


@pytest.mark.parametrize("interruption", ["battery", "loss", "stop"])
def test_command_is_not_dispatched_after_blocked_credentials_become_stale(
    tmp_path: Path, monkeypatch, interruption: str
) -> None:
    entered = threading.Event()
    release = threading.Event()
    command = Mock()

    def credentials() -> tuple[str, str]:
        entered.set()
        assert release.wait(2)
        return "user", "password"

    monkeypatch.setattr(monitor, "_read_nut_command_credentials", credentials)
    monkeypatch.setattr(monitor.subprocess, "run", command)
    online = _observation("OL", 100.0, monotonic_ns=1_200_000_000_000)
    battery = _observation("OB DISCHRG", 90.0, monotonic_ns=1_201_000_000_000)
    daemon = _daemon(tmp_path, (online, battery), TelemetryJsonlWriter(tmp_path))
    daemon.start()
    daemon._first_valid_observation_monotonic_ns = 0
    try:
        daemon.poll_once()
        assert entered.wait(1)
        if interruption == "stop":
            daemon.request_stop()
        elif interruption == "loss":
            daemon._telemetry.read = Mock(side_effect=OSError("offline"))
            assert daemon._run_poll_iteration() == (True, False)
        else:
            daemon.poll_once()
        release.set()
        daemon.shutdown()
        command.assert_not_called()
    finally:
        release.set()
        daemon.shutdown()


def test_stale_history_scan_does_not_record_attempt(tmp_path: Path, monkeypatch) -> None:
    entered = threading.Event()
    release = threading.Event()

    def history(*_args) -> bool:
        entered.set()
        assert release.wait(2)
        return False

    monkeypatch.setattr(self_test_dispatch, "has_recent_quick_test_or_blackout", history)
    online = _observation("OL", 100.0, monotonic_ns=1_200_000_000_000)
    battery = _observation("OB DISCHRG", 90.0, monotonic_ns=1_201_000_000_000)
    writer = TelemetryJsonlWriter(tmp_path)
    daemon = _daemon(tmp_path, (online, battery), writer)
    daemon.start()
    daemon._first_valid_observation_monotonic_ns = 0
    try:
        daemon.poll_once()
        assert entered.wait(1)
        daemon.poll_once()
        release.set()
        daemon.shutdown()
        assert not writer.self_test_attempts()
        assert daemon._last_self_test_check_date is None
    finally:
        release.set()
        daemon.shutdown()
