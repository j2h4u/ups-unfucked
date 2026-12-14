"""Exercise the storage worker independently of the safety polling loop."""

import logging
import threading

import src.background_storage as background_storage
from src.background_storage import BackgroundStorage


def test_full_queue_reports_gap_and_drains_in_order(caplog) -> None:
    entered = threading.Event()
    release = threading.Event()
    closed = threading.Event()
    seen: list[int] = []
    worker = BackgroundStorage(closed.set)

    def blocked() -> None:
        entered.set()
        release.wait(10)

    worker.start()
    try:
        assert worker.submit(blocked)
        assert entered.wait(2)
        for index in range(3600):
            assert worker.submit(lambda index=index: seen.append(index))
        with caplog.at_level(logging.CRITICAL):
            assert not worker.submit(lambda: seen.append(-1))
            assert not worker.submit(lambda: seen.append(-2))
        assert worker.skipped == 2
        assert not worker.learning_allowed
        assert "samples are being skipped" in caplog.text
    finally:
        release.set()
        worker.stop()
    assert closed.is_set()
    assert seen == list(range(3600))


def test_worker_exception_disables_learning_but_next_job_runs(caplog) -> None:
    completed = threading.Event()
    closed = threading.Event()
    worker = BackgroundStorage(closed.set)

    def fail() -> None:
        raise ValueError("storage failed")

    worker.start()
    try:
        assert worker.submit(fail)
        assert worker.submit(completed.set)
        assert completed.wait(2)
        assert not worker.learning_allowed
        assert "Storage worker failed" in caplog.text
    finally:
        worker.stop()
    assert closed.is_set()


def test_stop_timeout_defers_close_until_worker_drains(monkeypatch, caplog) -> None:
    entered = threading.Event()
    release = threading.Event()
    closed = threading.Event()
    seen: list[str] = []
    worker = BackgroundStorage(lambda: (seen.append("close"), closed.set()))

    def blocked() -> None:
        entered.set()
        release.wait(10)
        seen.append("first")

    monkeypatch.setattr(background_storage, "SHUTDOWN_DRAIN_SECONDS", 0.0)
    worker.start()
    try:
        assert worker.submit(blocked)
        assert entered.wait(2)
        assert worker.submit(lambda: seen.append("second"))
        worker.stop()
        assert not closed.is_set()
        assert "model ownership retained" in caplog.text
    finally:
        release.set()
    assert closed.wait(2)
    assert seen == ["first", "second", "close"]
