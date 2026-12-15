from datetime import datetime, timedelta

import pytest

from src.adapters.telemetry_evidence import evidence_from_row
from src.adapters.telemetry_jsonl import TelemetryJsonlWriter
from src.domain.values import BlackoutKind
from src.runtime_feedback import RuntimeFeedback
from tests.domain.test_model_feedback import _rows
from tests.test_runtime_cutover import _Model


def _episode(day):
    rows = _rows(delta_voltage=-0.24)
    for row in rows:
        at = datetime.fromisoformat(str(row["at"]).replace("Z", "+00:00"))
        row["at"] = (at + timedelta(days=day)).isoformat().replace("+00:00", "Z")
    return tuple(rows)


def _evidence(rows):
    return tuple(evidence_from_row(row) for row in rows)


def test_feedback_reconciles_failed_receipt_without_reusing_evidence(tmp_path, monkeypatch):
    writer = TelemetryJsonlWriter(tmp_path)
    model = _Model()
    feedback = RuntimeFeedback(writer, model, ())
    episodes = tuple(_episode(day) for day in range(3))
    for episode in episodes[:2]:
        feedback.completed(_evidence(episode), BlackoutKind.BLACKOUT_REAL)
    original = writer.upsert_model_update

    def fail(_receipt):
        raise OSError("history unavailable")

    monkeypatch.setattr(writer, "upsert_model_update", fail)
    with pytest.raises(OSError, match="history unavailable"):
        feedback.completed(_evidence(episodes[2]), BlackoutKind.BLACKOUT_REAL)
    assert model.ir_k == pytest.approx(0.013)
    monkeypatch.setattr(writer, "upsert_model_update", original)
    feedback.completed(_evidence(episodes[2]), BlackoutKind.BLACKOUT_REAL)
    assert len(model.apply_calls) == 1
    assert writer.ir_observations() == []
    restarted = RuntimeFeedback(writer, model, tuple(row for ep in episodes for row in ep))
    restarted.replay()
    assert len(model.apply_calls) == 1


def test_self_test_episode_is_not_learned_on_replay(tmp_path):
    writer = TelemetryJsonlWriter(tmp_path)
    model = _Model()
    feedback = RuntimeFeedback(writer, model, ())
    episode = _episode(0)
    feedback.remember_rows(_evidence(episode))
    feedback.completed(_evidence(episode), BlackoutKind.BLACKOUT_TEST)
    feedback.replay()
    assert writer.ir_observations() == []


def test_learning_stops_when_storage_has_a_gap(tmp_path, caplog):
    writer = TelemetryJsonlWriter(tmp_path)
    model = _Model()
    allowed = [True]
    feedback = RuntimeFeedback(writer, model, (), allowed=lambda: allowed[0])
    for day in range(2):
        feedback.completed(_evidence(_episode(day)), BlackoutKind.BLACKOUT_REAL)
    allowed[0] = False
    feedback.completed(_evidence(_episode(2)), BlackoutKind.BLACKOUT_REAL)
    assert len(writer.ir_observations()) == 2
    assert model.apply_calls == []
    assert "assessment incomplete: storage evidence has a gap" in caplog.text


def test_ambiguous_attempt_explains_exclusion(tmp_path, caplog):
    writer = TelemetryJsonlWriter(tmp_path)
    feedback = RuntimeFeedback(writer, _Model(), ())
    episode = _episode(0)
    start = datetime.fromisoformat(str(episode[0]["at"]).replace("Z", "+00:00"))
    feedback.record_attempt(start)
    feedback.completed(_evidence(episode), None)
    assert writer.ir_observations() == []
    assert "self-test attempt provenance is unresolved" in caplog.text


def test_gap_after_observation_prevents_model_update(tmp_path, monkeypatch, caplog):
    writer = TelemetryJsonlWriter(tmp_path)
    model = _Model()
    allowed = [True]
    feedback = RuntimeFeedback(writer, model, (), allowed=lambda: allowed[0])
    for day in range(2):
        feedback.completed(_evidence(_episode(day)), None)
    original = writer.record_ir_observation

    def record_then_gap(observation):
        result = original(observation)
        allowed[0] = False
        return result

    monkeypatch.setattr(writer, "record_ir_observation", record_then_gap)
    feedback.completed(_evidence(_episode(2)), None)
    assert len(writer.ir_observations()) == 3
    assert model.apply_calls == []
    assert "assessment incomplete: storage evidence has a gap" in caplog.text


def test_replay_does_not_learn_unproven_battery_episode(tmp_path, caplog):
    writer = TelemetryJsonlWriter(tmp_path)
    episode = _episode(0)
    for row in episode:
        if "OB" in str(row.get("status", "")).split():
            row["input_v"] = 230.0
    feedback = RuntimeFeedback(writer, _Model(), episode)
    feedback.replay()
    assert writer.ir_observations() == []
    assert "outage provenance is unresolved" in caplog.text


def test_live_confirmed_episode_keeps_existing_eligibility(tmp_path):
    writer = TelemetryJsonlWriter(tmp_path)
    episode = _episode(0)
    for row in episode:
        if "OB" in str(row.get("status", "")).split():
            row["input_v"] = 230.0
    feedback = RuntimeFeedback(writer, _Model(), ())
    feedback.completed(_evidence(episode), BlackoutKind.BLACKOUT_REAL)
    assert len(writer.ir_observations()) == 1
