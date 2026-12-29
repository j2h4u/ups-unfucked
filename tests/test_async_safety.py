"""The production loop keeps publishing while durable storage is stalled."""

import json
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from src.adapters.telemetry_jsonl import TelemetryJsonlWriter
from src.monitor import MonitorDaemon, RuntimeClocks, RuntimeDependencies
from src.monitor_config import Config
from src.runtime_repository import RuntimeRepository
from tests.test_runtime_cutover import _Model, _observation, _Publisher, _Telemetry


def _block_storage(monkeypatch, blocked_method, count):
    entered = threading.Event()
    release = threading.Event()
    drained = threading.Event()
    original_blocked = getattr(TelemetryJsonlWriter, blocked_method)
    original_write = TelemetryJsonlWriter.persist_rows
    writes = [0]

    def block(*args, **kwargs):
        entered.set()
        assert release.wait(10), "test did not release storage"
        return original_blocked(*args, **kwargs)

    def write(*args, **kwargs):
        result = (block if blocked_method == "persist_rows" else original_write)(*args, **kwargs)
        writes[0] += 1
        if writes[0] == count:
            drained.set()
        return result

    monkeypatch.setattr(TelemetryJsonlWriter, "persist_rows", write)
    if blocked_method != "persist_rows":
        monkeypatch.setattr(TelemetryJsonlWriter, blocked_method, block)
    return entered, release, drained


def _daemon_with_repository(tmp_path, observations, publisher, clocks):
    config = Config(model_dir=tmp_path)
    model = _Model()
    repository = RuntimeRepository(
        config,
        model,
        on_error=lambda error: None,
        clear_error=lambda: None,
        restore_recharge=lambda start, last: None,
    )
    daemon = MonitorDaemon(
        config,
        RuntimeDependencies(_Telemetry(observations), model, publisher, repository),
        clocks=clocks,
    )
    repository.set_self_test_callback(daemon._maybe_run_quick_self_test)
    return daemon


def test_ready_is_retried_when_notifier_reports_failure(tmp_path):
    sent = []
    daemon = _daemon_with_repository(
        tmp_path,
        (),
        _Publisher(),
        RuntimeClocks(notify=lambda message: sent.append(message) or False),
    )
    daemon._running = True
    assert not daemon._notify_iteration(True, False)
    assert not daemon._notify_iteration(True, False)
    assert sent.count("READY=1") == 2


def test_startup_failure_cleans_up_without_ready_and_preserves_primary_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notifications: list[str] = []
    daemon = _daemon_with_repository(
        tmp_path, (), _Publisher(), RuntimeClocks(notify=notifications.append)
    )
    stopped: list[bool] = []

    def fail_start() -> None:
        raise RuntimeError("startup failed")

    def fail_stop() -> None:
        stopped.append(True)
        raise RuntimeError("cleanup failed")

    monkeypatch.setattr(daemon._repository, "start", fail_start)
    monkeypatch.setattr(daemon._repository, "stop", fail_stop)
    with pytest.raises(RuntimeError, match="startup failed") as caught:
        daemon.run()
    assert stopped == [True]
    assert notifications == ["STOPPING=1"]
    assert any("cleanup failed" in note for note in caught.value.__notes__)


def test_cleanup_failure_surfaces_even_inside_unrelated_exception_handler(tmp_path: Path) -> None:
    daemon = _daemon_with_repository(tmp_path, (), _Publisher(), RuntimeClocks())
    daemon.request_stop()

    def fail_stop() -> None:
        raise RuntimeError("cleanup failed")

    daemon._repository.stop = fail_stop
    try:
        raise ValueError("unrelated")
    except ValueError:
        with pytest.raises(RuntimeError, match="cleanup failed"):
            daemon.run()


@pytest.mark.parametrize("blocked_method", ["persist_rows", "__init__"])
def test_run_keeps_safety_and_watchdog_live_during_long_storage_stall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked_method: str
) -> None:
    count = 301
    polls_done = threading.Event()
    resume = threading.Event()
    now = [0.0]
    notifications: list[str] = []
    observations = tuple(
        replace(
            _observation("OB DISCHRG LB", 5.0, monotonic_ns=i * 1_000_000_000, wall_offset_sec=i),
            battery_voltage_v=13.3 if i == 0 else 10.0,
            input_voltage_v=0.0,
        )
        for i in range(count)
    )
    entered, release, drained = _block_storage(monkeypatch, blocked_method, count)

    def sleep(seconds: float) -> None:
        now[0] += seconds
        if now[0] == 1:
            assert entered.wait(2), "storage worker did not start"
        if now[0] == count:
            polls_done.set()
            assert resume.wait(10), "test did not resume daemon"
        time.sleep(0.001)

    publisher = _Publisher()
    daemon = _daemon_with_repository(
        tmp_path,
        observations,
        publisher,
        RuntimeClocks(lambda: now[0], sleep, lambda message: notifications.append(message) or True),
    )
    errors: list[BaseException] = []

    def run() -> None:
        try:
            daemon.run()
        except BaseException as error:
            errors.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert entered.wait(2)
        assert polls_done.wait(3), "storage stalled the production safety loop"
        deadline = time.monotonic() + 3
        while (
            not publisher.publications
            or publisher.publications[-1].virtual_status_token != "OB DISCHRG LB"
        ):
            assert time.monotonic() < deadline
            time.sleep(0.001)
        assert 1 <= len(publisher.publications) <= count
        assert publisher.publications[-1].virtual_status_token == "OB DISCHRG LB"
        assert notifications.count("READY=1") == 1
        assert notifications.count("WATCHDOG=1") >= 1
        release.set()
        assert drained.wait(8), "queued observations were not drained"
        rows = [
            json.loads(line) for line in (tmp_path / "telemetry.jsonl").read_text().splitlines()
        ]
        assert len(rows) == count
        assert [row["at"] for row in rows] == sorted(row["at"] for row in rows)
        assert len({row["at"] for row in rows}) == count
    finally:
        daemon.request_stop()
        release.set()
        resume.set()
        thread.join(5)
    assert not thread.is_alive()
    assert not errors
