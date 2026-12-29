"""Exercise ordered repository storage independently of safety polling."""

import threading
import time
from pathlib import Path
from unittest.mock import Mock

import src.runtime_repository as runtime_repository
from src.adapters.telemetry_jsonl import TelemetryJsonlWriter
from src.application.errors import UncertainAppendError
from src.domain.values import BlackoutKind
from src.monitor_config import Config
from src.runtime_repository import RuntimeRepository
from tests.test_runtime_cutover import _observation


def _repository(path: Path, *, on_error: Mock, close: Mock) -> RuntimeRepository:
    model = Mock()
    model.close = close
    model.last_feedback.return_value = None
    return RuntimeRepository(
        Config(model_dir=path),
        model,
        on_error=on_error,
        clear_error=Mock(),
        restore_recharge=Mock(),
    )


def _wait_ready(worker: RuntimeRepository) -> None:
    deadline = time.monotonic() + 2
    while not worker.learning_allowed and time.monotonic() < deadline:
        time.sleep(0.001)
    assert worker.learning_allowed


def _submit(worker: RuntimeRepository, index: int) -> None:
    worker.observe(
        _observation("OB DISCHRG", 90.0, wall_offset_sec=index),
        BlackoutKind.BLACKOUT_REAL,
        index,
        True,
    )


def test_full_queue_reports_gap_and_drains_in_order(tmp_path, monkeypatch) -> None:
    entered = threading.Event()
    release = threading.Event()
    seen: list[str] = []
    errors, close = Mock(), Mock()

    def persist(_writer, update) -> None:
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
        seen.extend(row.timestamp for row in update.rows)

    monkeypatch.setattr(TelemetryJsonlWriter, "persist_rows", persist)
    worker = _repository(tmp_path, on_error=errors, close=close)
    worker.start()
    try:
        _wait_ready(worker)
        _submit(worker, 0)
        assert entered.wait(2)
        for index in range(1, 3601):
            _submit(worker, index)
        _submit(worker, 3601)
        _submit(worker, 3602)
        assert worker.skipped == 2
        assert not worker.learning_allowed
        errors.assert_called_once()
        assert "samples skipped" in errors.call_args.args[0]
    finally:
        release.set()
        worker.stop()
    close.assert_called_once()
    assert seen == [
        _observation("OB DISCHRG", 90.0, wall_offset_sec=index)
        .wall_time_utc.isoformat(timespec="seconds")
        .replace("+00:00", "Z")
        for index in range(3601)
    ]


def test_rejected_first_outage_preserves_pre_outage_rows(tmp_path, monkeypatch) -> None:
    entered = threading.Event()
    release = threading.Event()
    seen: list[str] = []
    errors, close = Mock(), Mock()

    def persist(_writer, update) -> None:
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
        seen.extend(row.timestamp for row in update.rows)

    monkeypatch.setattr(TelemetryJsonlWriter, "persist_rows", persist)
    worker = _repository(tmp_path, on_error=errors, close=close)
    worker.start()
    try:
        _wait_ready(worker)
        worker.observe(_observation("OL", 90.0), BlackoutKind.ONLINE, 0, True)
        assert entered.wait(2)
        for index in range(1, 3601):
            worker.observe(
                _observation("OL", 90.0, wall_offset_sec=index), BlackoutKind.ONLINE, index, True
            )
        worker.observe(
            _observation("OB DISCHRG", 90.0, wall_offset_sec=3601),
            BlackoutKind.BLACKOUT_REAL,
            3601,
            True,
        )
        assert worker.skipped == 1
        release.set()
        deadline = time.monotonic() + 2
        while worker._queue.full() and time.monotonic() < deadline:
            time.sleep(0.001)
        assert not worker._queue.full()
        worker.observe(
            _observation("OB DISCHRG", 90.0, wall_offset_sec=3602),
            BlackoutKind.BLACKOUT_REAL,
            3602,
            True,
        )
    finally:
        release.set()
        worker.stop()

    assert seen[-4:] == [
        "2026-08-22T00:59:58Z",
        "2026-08-22T00:59:59Z",
        "2026-08-22T01:00:00Z",
        "2026-08-22T01:00:02Z",
    ]
    assert "2026-08-22T01:00:01Z" not in seen
    assert "storage queue full" in errors.call_args_list[0].args[0]
    close.assert_called_once()


def test_worker_exception_disables_learning_and_retries_in_order(tmp_path, monkeypatch) -> None:
    failed = threading.Event()
    completed = threading.Event()
    seen: list[str] = []
    close = Mock()

    def on_error(_message) -> None:
        failed.set()

    def persist(_writer, update) -> None:
        if not failed.is_set():
            raise ValueError("storage failed")
        seen.extend(row.timestamp for row in update.rows)
        if len(seen) == 2:
            completed.set()

    monkeypatch.setattr(TelemetryJsonlWriter, "persist_rows", persist)
    monkeypatch.setattr(runtime_repository, "_RETRY_SECONDS", 0.2)
    worker = _repository(tmp_path, on_error=on_error, close=close)
    worker.start()
    try:
        _wait_ready(worker)
        _submit(worker, 0)
        assert failed.wait(2)
        assert not worker.learning_allowed
        _submit(worker, 1)
        assert completed.wait(2)
        assert seen == ["2026-08-22T00:00:00Z", "2026-08-22T00:00:01Z"]
    finally:
        worker.stop()
    close.assert_called_once()


def test_stop_timeout_defers_model_close_until_worker_drains(tmp_path, monkeypatch, caplog) -> None:
    entered = threading.Event()
    release = threading.Event()
    closed = threading.Event()
    seen: list[str] = []

    def persist(_writer, update) -> None:
        if not entered.is_set():
            entered.set()
            assert release.wait(10)
        seen.extend(row.timestamp for row in update.rows)

    def close() -> None:
        seen.append("close")
        closed.set()

    monkeypatch.setattr(TelemetryJsonlWriter, "persist_rows", persist)
    monkeypatch.setattr(runtime_repository, "_DRAIN_SECONDS", 0.0)
    worker = _repository(tmp_path, on_error=Mock(), close=close)
    worker.start()
    try:
        _wait_ready(worker)
        _submit(worker, 0)
        assert entered.wait(2)
        _submit(worker, 1)
        worker.stop()
        assert not closed.is_set()
        assert "model ownership retained" in caplog.text
    finally:
        release.set()
    assert closed.wait(2)
    assert seen == ["2026-08-22T00:00:00Z", "2026-08-22T00:00:01Z", "close"]


def test_stop_retries_failed_raw_without_running_callback(tmp_path, monkeypatch) -> None:
    failed = threading.Event()
    calls = []
    original = TelemetryJsonlWriter.persist_rows

    def persist(writer, update):
        if update.rows and update.rows[-1].raw_status.startswith("OL"):
            calls.append(1)
        if len(calls) == 1:
            failed.set()
            raise OSError("temporary")
        original(writer, update)

    monkeypatch.setattr(TelemetryJsonlWriter, "persist_rows", persist)
    monkeypatch.setattr(runtime_repository, "_RETRY_SECONDS", 0.01)
    worker = _repository(tmp_path, on_error=Mock(), close=Mock())
    callback = Mock()
    worker.set_self_test_callback(callback)
    worker.start()
    _wait_ready(worker)
    _submit(worker, 0)
    worker.observe(_observation("OL", 90.0, wall_offset_sec=1), BlackoutKind.ONLINE, 1, True)
    assert failed.wait(2)
    worker.stop()
    assert len(calls) == 2
    assert len(TelemetryJsonlWriter(tmp_path).restore_records()) == 2
    assert callback.call_count <= 1


def test_uncertain_raw_append_stops_worker_and_rejects_next_sample(tmp_path, monkeypatch) -> None:
    closed = threading.Event()
    errors = Mock()
    persist = Mock(side_effect=UncertainAppendError("rollback failed"))
    monkeypatch.setattr(TelemetryJsonlWriter, "persist_rows", persist)
    worker = _repository(tmp_path, on_error=errors, close=closed.set)
    worker.start()
    _wait_ready(worker)
    _submit(worker, 0)
    assert closed.wait(2)
    _submit(worker, 1)
    assert worker.skipped == 1
    assert not worker.learning_allowed
    assert persist.call_count == 1
    assert any("uncertain" in call.args[0] for call in errors.call_args_list)
    assert "worker stopped" in errors.call_args.args[0]


def test_stop_recovers_summary_when_raw_queue_is_empty(tmp_path, monkeypatch) -> None:
    failed = threading.Event()
    original = TelemetryJsonlWriter.persist_summary
    attempts = []

    def persist(writer, update):
        attempts.append(1)
        if len(attempts) == 1:
            failed.set()
            raise OSError("temporary")
        original(writer, update)

    monkeypatch.setattr(TelemetryJsonlWriter, "persist_summary", persist)
    monkeypatch.setattr(runtime_repository, "_RETRY_SECONDS", 0.01)
    errors = Mock()
    worker = _repository(tmp_path, on_error=errors, close=Mock())
    worker.start()
    _wait_ready(worker)
    _submit(worker, 0)
    worker.observe(_observation("OL", 90.0, wall_offset_sec=1), BlackoutKind.ONLINE, 1, True)
    assert failed.wait(2)
    worker.stop()
    assert len(attempts) == 2
    assert TelemetryJsonlWriter(tmp_path).event_kinds()
    assert not any("assessment incomplete" in call.args[0] for call in errors.call_args_list)
