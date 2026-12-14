import threading
from pathlib import Path

import src.monitor as monitor
from src.adapters.telemetry_jsonl import TelemetryJsonlWriter
from src.domain.values import BlackoutKind
from tests.test_runtime_cutover import _daemon, _observation


def test_pending_command_does_not_delay_polls_or_attribute_unconfirmed_cal(
    tmp_path: Path, monkeypatch
) -> None:
    entered = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def command() -> None:
        entered.set()
        release.wait(2)
        finished.set()

    monkeypatch.setattr(monitor, "_run_quick_self_test", command)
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
    monkeypatch.setattr(monitor, "_run_quick_self_test", lambda: finished.set())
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
