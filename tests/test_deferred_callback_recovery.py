"""A failed deferred self-test attempt must not kill archive storage."""

import json
import time
from threading import Event, Thread

import pytest

import src.monitor as monitor
from src.adapters.telemetry_jsonl import TelemetryJsonlWriter
from src.domain.values import BlackoutKind
from src.monitor_config import Config
from src.runtime_feedback import RuntimeFeedback
from src.runtime_repository import RuntimeRepository
from tests.monitor_steps import poll_once
from tests.test_runtime_cutover import _daemon, _Model, _observation


def test_deferred_attempt_write_failure_keeps_archive_alive(tmp_path, monkeypatch):
    failed = Event()
    calls = []
    repository = RuntimeRepository(
        Config(model_dir=tmp_path),
        _Model(),
        on_error=lambda error: failed.set(),
        clear_error=lambda: None,
        restore_recharge=lambda start, last: None,
    )

    def callback(observation, kind, generation, valid, activity):
        calls.append(generation)
        if len(calls) == 1:
            return False
        activity[1](observation.wall_time_utc)
        return True

    def fail_attempt(*args):
        raise OSError("attempt write failed")

    monkeypatch.setattr(RuntimeFeedback, "record_attempt", fail_attempt)
    repository.set_self_test_callback(callback)
    repository.start()
    try:
        deadline = time.monotonic() + 3
        while not repository.learning_allowed:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        first = _observation("OL", 100.0, monotonic_ns=1_000_000_000)
        repository.observe(first, BlackoutKind.ONLINE, 1, True)
        assert failed.wait(3)
        assert calls == [1, 1]
        for index in (1, 2):
            observation = _observation(
                "OB",
                80.0,
                monotonic_ns=(index + 1) * 1_000_000_000,
                wall_offset_sec=index,
            )
            repository.observe(observation, BlackoutKind.BLACKOUT_REAL, index + 1, True)
        deadline = time.monotonic() + 3
        while repository._queue.unfinished_tasks:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        assert repository._thread.is_alive()
    finally:
        repository.stop()
    rows = [json.loads(line) for line in (tmp_path / "telemetry.jsonl").read_text().splitlines()]
    assert [row["at"] for row in rows] == [
        "2026-08-22T00:00:00Z",
        "2026-08-22T00:00:01Z",
        "2026-08-22T00:00:02Z",
    ]


@pytest.mark.parametrize("first", ["archive", "publication"])
def test_self_test_waits_for_both_real_acknowledgments(tmp_path, monkeypatch, first):
    entered, release, command = Event(), Event(), Event()
    original_persist = TelemetryJsonlWriter.persist_rows

    def persist(*args):
        if first == "publication":
            entered.set()
            assert release.wait(5)
        return original_persist(*args)

    monkeypatch.setattr(TelemetryJsonlWriter, "persist_rows", persist)
    monkeypatch.setattr(
        monitor, "_run_quick_self_test", lambda allowed: allowed() and command.set()
    )
    observation = _observation("OL", 100, monotonic_ns=1_200_000_000_000)
    daemon = _daemon(tmp_path, (observation,))
    publish = daemon._publisher.publish

    def delayed_publish(context):
        if first == "archive":
            entered.set()
            assert release.wait(5)
        return publish(context)

    daemon._publisher.publish = delayed_publish
    daemon.start()
    daemon._first_valid_observation_monotonic_ns = 0
    deadline = time.monotonic() + 3
    while not daemon._repository.learning_allowed:
        assert time.monotonic() < deadline
        time.sleep(0.01)
    worker = Thread(target=poll_once, args=(daemon,))
    worker.start()
    try:
        assert entered.wait(3)
        if first == "archive":
            deadline = time.monotonic() + 3
            while daemon._repository._deferred is None:
                assert time.monotonic() < deadline
                time.sleep(0.01)
        else:
            worker.join(3)
            assert not worker.is_alive()
        assert not command.is_set()
        release.set()
        worker.join(3)
        assert not worker.is_alive()
        assert command.wait(3)
    finally:
        release.set()
        worker.join(3)
        daemon.shutdown()
