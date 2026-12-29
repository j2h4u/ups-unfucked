import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

import src.adapters.nut_self_test as nut_self_test
import src.monitor as monitor
import src.runtime_repository as runtime_repository
import src.self_test_dispatch as self_test_dispatch
from src.adapters.telemetry_jsonl import TelemetryJsonlWriter
from tests.monitor_steps import poll_once, run_poll_iteration
from tests.test_runtime_cutover import _daemon, _observation


def _wait_ready(daemon):
    deadline = time.monotonic() + 2
    while not daemon._repository.learning_allowed and time.monotonic() < deadline:
        time.sleep(0.001)
    assert daemon._repository.learning_allowed


def test_pending_command_does_not_delay_polls_or_attribute_unconfirmed_cal(
    tmp_path: Path, monkeypatch
) -> None:
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def command(allowed) -> None:
        assert allowed()
        entered.set()
        release.wait(2)
        finished.set()

    monkeypatch.setattr(monitor, "_run_quick_self_test", command)
    monkeypatch.setattr(runtime_repository, "_DRAIN_SECONDS", 0.01)
    online = _observation("OL", 100.0, monotonic_ns=1_200_000_000_000)
    cal = _observation("CAL", 90.0, monotonic_ns=1_201_000_000_000)
    writer = TelemetryJsonlWriter(tmp_path)
    daemon = _daemon(tmp_path, (online, cal, online))
    daemon.start()
    daemon._first_valid_observation_monotonic_ns = 0
    try:
        _wait_ready(daemon)
        poll_once(daemon)
        assert entered.wait(1)
        assert writer.self_test_attempts()
        poll_once(daemon)
        assert daemon._attribution.state == "real"
        daemon.shutdown()
        assert not finished.is_set()
    finally:
        release.set()
        assert finished.wait(1)


def test_successful_command_is_attributed_after_result(tmp_path: Path, monkeypatch) -> None:
    finished = threading.Event()
    monkeypatch.setattr(
        monitor, "_run_quick_self_test", lambda allowed: allowed() and finished.set()
    )
    online = _observation("OL", 100.0, monotonic_ns=1_200_000_000_000)
    cal = _observation("CAL", 90.0, monotonic_ns=1_201_000_000_000)
    daemon = _daemon(tmp_path, (online, cal))
    daemon._self_test_dispatch._monotonic = lambda: 1200.5
    daemon.start()
    daemon._first_valid_observation_monotonic_ns = 0
    try:
        _wait_ready(daemon)
        poll_once(daemon)
        assert finished.wait(1)
        # The event inside the command precedes publication of the result.
        deadline = time.monotonic() + 1
        while daemon._self_test_dispatch.phase != self_test_dispatch.DispatchPhase.RESULT:
            assert time.monotonic() < deadline
            time.sleep(0.001)
        poll_once(daemon)
        assert daemon._attribution.state == "test"
    finally:
        daemon.shutdown()


def test_worker_start_failure_does_not_break_safety_poll(tmp_path: Path, monkeypatch) -> None:
    def fail_start(_thread) -> None:
        raise RuntimeError("no threads")

    monkeypatch.setattr(threading.Thread, "start", fail_start)
    online = _observation("OL", 100.0, monotonic_ns=1_200_000_000_000)
    daemon = _daemon(tmp_path, (online,))
    daemon.start()
    daemon._first_valid_observation_monotonic_ns = 0
    try:
        assert run_poll_iteration(daemon) == (True, True)
        assert not daemon._self_test_dispatch.in_flight
    finally:
        daemon.shutdown()


@pytest.mark.parametrize("interruption", ["battery", "loss", "expired", "stop"])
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

    monkeypatch.setattr(nut_self_test, "read_credentials", credentials)
    monkeypatch.setattr(nut_self_test.subprocess, "run", command)
    online = _observation("OL", 100.0, monotonic_ns=1_200_000_000_000)
    battery = _observation("OB DISCHRG", 90.0, monotonic_ns=1_201_000_000_000)
    daemon = _daemon(tmp_path, (online, battery))
    now = [1200.0]
    daemon._monotonic_clock = lambda: now[0]
    daemon.start()
    daemon._first_valid_observation_monotonic_ns = 0
    try:
        _wait_ready(daemon)
        poll_once(daemon)
        assert entered.wait(1)
        if interruption == "stop":
            daemon.request_stop()
        elif interruption == "loss":
            daemon._telemetry.read = Mock(side_effect=OSError("offline"))
            assert run_poll_iteration(daemon) == (True, False)
        elif interruption == "expired":
            now[0] += 300.0
        else:
            poll_once(daemon)
        release.set()
        deadline = time.monotonic() + 1
        while daemon._self_test_dispatch.phase != self_test_dispatch.DispatchPhase.RESULT:
            assert time.monotonic() < deadline
            time.sleep(0.001)
        command.assert_not_called()
    finally:
        release.set()
        daemon.shutdown()


@pytest.mark.parametrize("age, due", [(14, False), (15, True)])
def test_cooldown_uses_in_memory_activity(tmp_path: Path, age: int, due: bool) -> None:
    now = datetime(2026, 8, 22, tzinfo=timezone.utc)
    record = Mock()
    result = self_test_dispatch.record_due_self_test(
        True, now, now - timedelta(days=age), record, lambda: True
    )
    assert result is due
    assert record.call_count == int(due)


def test_unsupported_endpoint_does_not_record_attempt() -> None:
    record = Mock()
    now = datetime(2026, 8, 22, tzinfo=timezone.utc)
    assert not nut_self_test.supports_endpoint("other", "localhost", 3493)
    assert not self_test_dispatch.record_due_self_test(False, now, None, record, lambda: True)
    record.assert_not_called()


def test_stale_observation_does_not_record_attempt(tmp_path: Path) -> None:
    record = Mock()
    now = datetime(2026, 8, 22, tzinfo=timezone.utc)
    entered = threading.Event()
    release = threading.Event()
    stale = threading.Event()

    def allowed() -> bool:
        entered.set()
        assert release.wait(2)
        return not stale.is_set()

    worker = threading.Thread(
        target=self_test_dispatch.record_due_self_test,
        args=(True, now, None, record, allowed),
    )
    worker.start()
    try:
        assert entered.wait(2)
        stale.set()
    finally:
        release.set()
        worker.join(2)
    assert not worker.is_alive()
    record.assert_not_called()


def test_storage_failure_prevents_attempt_dispatch(tmp_path: Path) -> None:
    record = Mock(side_effect=OSError("storage unavailable"))
    now = datetime(2026, 8, 22, tzinfo=timezone.utc)
    with pytest.raises(OSError):
        self_test_dispatch.record_due_self_test(True, now, None, record, lambda: True)
