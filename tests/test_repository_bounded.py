"""Bounded B2 contract: FIFO retry and restart after an orderly stop.

Explore all abstract event sequences through length five, shortest first, then
check every enabled successful step decreases outstanding work until stop.
Failures may stutter; progress assumes enabled successful steps eventually run.
Expiry reports unresolved work rather than completing it. Generated real-worker
cases cover up to two raw or summary failures, followed by the next episode.
The model has one admitted terminal and omits multiple producers, arbitrary disk
stalls and model-code equivalence. Crash may discard unpersisted RAM.
"""

import os
from dataclasses import replace
from itertools import product
from multiprocessing import get_context
from unittest.mock import Mock

import pytest

import src.runtime_repository as runtime_repository
from src.adapters.telemetry_jsonl import TelemetryJsonlWriter
from src.domain.values import BlackoutKind
from tests.repository_wait import wait_idle
from tests.test_background_storage import _repository, _submit, _wait_ready
from tests.test_runtime_cutover import _observation


def _spec(attempts):
    """A sample commits at its first successful attempt, never on failure."""
    return next((index + 1 for index, failure in enumerate(attempts) if not failure), None)


def _transition(state, event):
    """One admitted terminal; failures stutter, stop does not replace the phase."""
    if state[0] == "stopped":
        return state
    return _advance(state, event)


def _advance(state, event):
    phase, raw, summary, assessment, stopping, gap = state
    if event == "restore_ok" and phase == "restoring":
        phase = "replaying"
    elif event == "replay_done" and phase == "replaying" and raw:
        phase = "steady"
    elif event == "raw_ok" and phase == "replaying":
        raw = True
    elif event == "summary_ok" and raw:
        summary = True
    elif event == "assessment_ok" and summary and phase == "steady" and not gap:
        assessment = True
    elif event == "exclude" and gap and summary and phase == "steady":
        assessment = True
    elif event == "gap" and not assessment:
        gap = True
    elif event == "stop":
        stopping = True
    elif (
        event in {"finish", "expire"}
        and stopping
        and (event == "expire" or all((assessment, summary, raw)))
    ):
        phase = "stopped"
    return phase, raw, summary, assessment, stopping, gap


def test_bounded_transition_spec_safety_and_recovery():
    events = (
        "restore_ok",
        "raw_fail",
        "raw_ok",
        "replay_done",
        "summary_ok",
        "assessment_ok",
        "stop",
        "gap",
        "exclude",
        "finish",
        "expire",
    )
    reached = set()
    for size in range(6):
        for sequence in product(events, repeat=size):
            state = ("restoring", False, False, False, False, False)
            for event in sequence:
                state = _transition(state, event)
                _, raw, summary, assessment, _, _ = state
                assert not summary or raw
                assert not assessment or summary
            reached.add(state)
    assert any(state[0] == "replaying" and state[4] for state in reached)
    # Mutant allowing summary on failed raw violates the first safety property.
    assert not any(not raw and summary for _, raw, summary, _, _, _ in reached)
    for state in reached:
        _assert_recovery_progress(_transition(state, "stop"))


def _rank(state):
    phase, raw, summary, assessment, _, _ = state
    return {"restoring": 3, "replaying": 2, "steady": 1, "stopped": 0}[phase] + sum(
        not value for value in (raw, summary, assessment)
    )


def _assert_recovery_progress(initial):
    pending = [initial]
    visited = set()
    events = (
        "restore_ok",
        "raw_ok",
        "replay_done",
        "summary_ok",
        "assessment_ok",
        "exclude",
        "finish",
    )
    while pending:
        state = pending.pop()
        if state in visited or state[0] == "stopped":
            continue
        visited.add(state)
        successors = {_transition(state, event) for event in events} - {state}
        assert successors
        assert all(_rank(next_state) < _rank(state) for next_state in successors)
        pending.extend(successors)


def test_gap_rejects_assessment_until_explicit_exclusion():
    state = ("steady", True, True, False, True, True)
    assert _transition(state, "assessment_ok") == state
    assert _transition(state, "exclude")[3]


def test_progress_check_rejects_stalled_raw_mutant(monkeypatch):
    transition = _transition

    def mutant(state, event):
        return state if event == "raw_ok" else transition(state, event)

    monkeypatch.setitem(globals(), "_transition", mutant)
    with pytest.raises(AssertionError):
        _assert_recovery_progress(("restoring", False, False, False, True, False))


def test_bounded_spec_rejects_success_on_failed_write():
    patterns = [p for size in range(1, 4) for p in product((False, True), repeat=size)]
    assert _spec((True, True, False)) == 3
    assert _spec((True, True, True)) is None
    assert any(1 != _spec(p) for p in patterns)  # Mutant acknowledges the first attempt.


@pytest.mark.parametrize("failures", [0, 1, 2])
def test_generated_retry_then_restart_preserves_next_episode(tmp_path, monkeypatch, failures):
    attempts = []
    original = TelemetryJsonlWriter.persist_rows

    def persist(writer, update):
        attempts.append(len(attempts) < failures)
        if attempts[-1]:
            raise OSError("injected")
        original(writer, update)

    monkeypatch.setattr(TelemetryJsonlWriter, "persist_rows", persist)
    monkeypatch.setattr(runtime_repository, "_RETRY_SECONDS", 0.001)
    errors = Mock()
    worker = _repository(tmp_path, on_error=errors, close=Mock())
    worker.start()
    _wait_ready(worker)
    _submit(worker, 0)
    worker.stop()
    assert len(attempts) == _spec(attempts) == failures + 1
    monkeypatch.setattr(TelemetryJsonlWriter, "persist_rows", original)
    restarted = _repository(tmp_path, on_error=errors, close=Mock())
    restarted.start()
    _wait_ready(restarted)
    restarted.observe(_observation("OL", 90.0, wall_offset_sec=1), BlackoutKind.ONLINE, 1, True)
    restarted.stop()
    rows = TelemetryJsonlWriter(tmp_path).restore_records()
    assert [row["status"] for row in rows] == ["OB DISCHRG", "OL"]


@pytest.mark.parametrize("failures", [0, 1, 2])
def test_generated_summary_retry_then_next_episode(tmp_path, monkeypatch, failures):
    calls = []
    original = TelemetryJsonlWriter.persist_summary

    def persist(writer, update):
        calls.append(1)
        if len(calls) <= failures:
            raise OSError("injected summary failure")
        original(writer, update)

    monkeypatch.setattr(TelemetryJsonlWriter, "persist_summary", persist)
    monkeypatch.setattr(runtime_repository, "_RETRY_SECONDS", 0.001)
    worker = _repository(tmp_path, on_error=Mock(), close=Mock())
    worker.start()
    _wait_ready(worker)
    _submit(worker, 0)
    worker.observe(_observation("OL", 90.0, wall_offset_sec=1), BlackoutKind.ONLINE, 1, True)
    worker.stop()
    assert len(calls) == failures + 1
    restarted = _repository(tmp_path, on_error=Mock(), close=Mock())
    restarted.start()
    _wait_ready(restarted)
    _submit(restarted, 2)
    restarted.observe(_observation("OL", 90.0, wall_offset_sec=3), BlackoutKind.ONLINE, 3, True)
    restarted.stop()
    rows = TelemetryJsonlWriter(tmp_path).restore_records()
    assert [row["status"] for row in rows] == ["OB DISCHRG", "OL", "OB DISCHRG", "OL"]
    assert len(TelemetryJsonlWriter(tmp_path).event_kinds()) == 2


def _crash_after_write(path):
    worker = _repository(path, on_error=Mock(), close=Mock())
    worker.start()
    _wait_ready(worker)
    _submit(worker, 0)
    os._exit(0 if wait_idle(worker, 3) else 1)


def test_crash_after_durable_raw_restart_closes_episode(tmp_path):
    process = get_context("spawn").Process(target=_crash_after_write, args=(tmp_path,))
    process.start()
    try:
        process.join(15)
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.terminate()
            process.join(5)
    worker = _repository(tmp_path, on_error=Mock(), close=Mock())
    worker.start()
    _wait_ready(worker)
    worker.observe(_observation("OL", 90.0, wall_offset_sec=1), BlackoutKind.ONLINE, 1, True)
    worker.stop()
    rows = TelemetryJsonlWriter(tmp_path).restore_records()
    assert [row["status"] for row in rows] == ["OB DISCHRG", "OL"]


def test_unknown_cal_origin_is_not_blackout_after_restart(tmp_path):
    worker = _repository(tmp_path, on_error=Mock(), close=Mock())
    worker.start()
    _wait_ready(worker)
    worker.observe(_observation("OL CAL", 90.0), BlackoutKind.BLACKOUT_TEST, 0, True)
    worker.stop()
    worker = _repository(tmp_path, on_error=Mock(), close=Mock())
    worker.start()
    _wait_ready(worker)
    worker.observe(_observation("OL", 90.0, wall_offset_sec=1), BlackoutKind.ONLINE, 1, True)
    worker.stop()
    writer = TelemetryJsonlWriter(tmp_path)
    assert [row["status"] for row in writer.restore_records()] == ["OL CAL", "OL"]
    assert "blackout" not in writer.event_kinds().values()


@pytest.mark.parametrize("status,input_v,expected", [("OL CAL", 230.0, False), ("OB", 0.0, True)])
def test_restored_unknown_only_becomes_real_on_hard_ob(tmp_path, status, input_v, expected):
    worker = _repository(tmp_path, on_error=Mock(), close=Mock())
    worker.start()
    _wait_ready(worker)
    worker.observe(_observation("OL CAL", 90.0), BlackoutKind.BLACKOUT_TEST, 0, True)
    worker.stop()
    worker = _repository(tmp_path, on_error=Mock(), close=Mock())
    worker.start()
    _wait_ready(worker)
    sample = replace(_observation(status, 90.0, wall_offset_sec=1), input_voltage_v=input_v)
    worker.observe(sample, BlackoutKind.BLACKOUT_REAL, 1, True)
    worker.observe(_observation("OL", 90.0, wall_offset_sec=2), BlackoutKind.ONLINE, 2, True)
    worker.stop()
    assert ("blackout" in TelemetryJsonlWriter(tmp_path).event_kinds().values()) is expected
