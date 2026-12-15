import json
from datetime import datetime, timedelta

import pytest

from src.adapters.model_owner import ModelOwner
from src.adapters.telemetry_evidence import evidence_from_row
from src.adapters.telemetry_jsonl import TelemetryJsonlWriter
from src.application.episode_tracker import EpisodeTracker
from src.application.feedback import learning_evidence
from src.domain.model_feedback import extract_ir_observation
from src.domain.values import BlackoutKind, PhysicalObservation
from src.runtime_feedback import RuntimeFeedback
from tests.domain.test_model_feedback import _rows
from tests.test_runtime_cutover import _Model


def _episode(day: int, delta_voltage: float) -> tuple[dict[str, object], ...]:
    rows = _rows(delta_voltage=delta_voltage)
    for row in rows:
        moment = datetime.fromisoformat(str(row["at"]).replace("Z", "+00:00"))
        row["at"] = (moment + timedelta(days=day)).isoformat().replace("+00:00", "Z")
    return tuple(rows)


def test_learning_survives_restart_and_uses_evidence_once(tmp_path) -> None:
    episodes = tuple(_episode(day, delta) for day, delta in enumerate((-0.36, -0.24, -0.24, -0.24)))
    model = _Model()
    writer = TelemetryJsonlWriter(tmp_path)
    feedback = RuntimeFeedback(writer, model, writer.restore_records())
    for episode in episodes[:3]:
        feedback.completed(
            tuple(evidence_from_row(row) for row in episode), BlackoutKind.BLACKOUT_REAL
        )
    assert model.apply_calls == []

    restarted_writer = TelemetryJsonlWriter(tmp_path)
    restarted = RuntimeFeedback(restarted_writer, model, restarted_writer.restore_records())
    for episode in episodes:
        restarted.completed(
            tuple(evidence_from_row(row) for row in episode), BlackoutKind.BLACKOUT_REAL
        )
    assert model.ir_k == pytest.approx(0.013)
    assert len(model.apply_calls) == 1
    for episode in episodes:
        restarted.completed(
            tuple(evidence_from_row(row) for row in episode), BlackoutKind.BLACKOUT_REAL
        )
    assert len(model.apply_calls) == 1
    rows = [json.loads(line) for line in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert sum(row["kind"] == "ir_observation" for row in rows) == 4
    updates = [row for row in rows if row["kind"] == "model_update"]
    assert len(updates) == 1
    assert updates[0]["event_at"] == "2026-08-25T00:00:00Z"


def test_replay_does_not_apply_future_evidence_to_old_event(tmp_path) -> None:
    episodes = tuple(_episode(day, -0.24) for day in range(3))
    writer = TelemetryJsonlWriter(tmp_path)
    for episode in episodes:
        observation = extract_ir_observation(
            learning_evidence(tuple(evidence_from_row(row) for row in episode))
        )
        assert observation is not None
        writer.record_ir_observation(observation)
    model = _Model()
    feedback = RuntimeFeedback(writer, model, writer.restore_records())
    for episode in episodes:
        feedback.completed(
            tuple(evidence_from_row(row) for row in episode), BlackoutKind.BLACKOUT_REAL
        )
    assert len(model.apply_calls) == 1
    assert model.receipt is not None
    assert model.receipt["event_at"] == "2026-08-24T00:00:00Z"
    for episode in episodes:
        feedback.completed(
            tuple(evidence_from_row(row) for row in episode), BlackoutKind.BLACKOUT_REAL
        )
    assert len(model.apply_calls) == 1


def test_raw_journal_replays_after_crash_with_real_model_owner(tmp_path) -> None:
    path = tmp_path / "model.json"
    owner = ModelOwner.open_runtime(path, create_if_missing=True)
    writer = TelemetryJsonlWriter(tmp_path)
    tracker = EpisodeTracker()
    feedback = RuntimeFeedback(writer, owner, writer.restore_records())
    feedback.replay()
    episodes = tuple(_episode(day, delta) for day, delta in enumerate((-0.36, -0.24, -0.24, -0.24)))
    for index, episode in enumerate(episodes):
        for row in episode:
            status = str(row["status"])
            observation = PhysicalObservation(
                monotonic_ns=1,
                wall_time_utc=datetime.fromisoformat(str(row["at"]).replace("Z", "+00:00")),
                raw_status=status,
                battery_voltage_v=float(row["battery_v"]),
                load_percent=float(row["load_pct"]),
                input_voltage_v=0.0 if "OB" in status else 230.0,
                battery_pct=100.0,
                runtime_s=600.0,
                output_v=230.0,
            )
            update = tracker.observe(
                observation, BlackoutKind.BLACKOUT_REAL if "OB" in status else BlackoutKind.ONLINE
            )
            writer.persist_rows(update)
            writer.persist_summary(update)
        completed = update.completed
        assert completed is not None
        if index < 3:
            feedback.completed(completed, BlackoutKind.BLACKOUT_REAL)
    assert owner.current_snapshot().ir_k_v_per_pp == 0.015
    assert len(writer.ir_observations()) == 3
    raw_before = (tmp_path / "telemetry.jsonl").read_bytes()
    owner.close()

    owner = ModelOwner.open_runtime(path)
    try:
        restarted_writer = TelemetryJsonlWriter(tmp_path)
        restarted = RuntimeFeedback(restarted_writer, owner, restarted_writer.restore_records())
        restarted.replay()
        assert owner.current_snapshot().ir_k_v_per_pp == pytest.approx(0.013)
        assert (tmp_path / "telemetry.jsonl").read_bytes() == raw_before
        first_model = path.read_bytes()
        restarted.replay()
        assert path.read_bytes() == first_model
        history = [
            json.loads(line) for line in (tmp_path / "history.jsonl").read_text().splitlines()
        ]
        assert sum(row["kind"] == "ir_observation" for row in history) == 4
        assert sum(row["kind"] == "model_update" for row in history) == 1
    finally:
        owner.close()

    owner = ModelOwner.open_runtime(path)
    try:
        restarted_writer = TelemetryJsonlWriter(tmp_path)
        RuntimeFeedback(restarted_writer, owner, restarted_writer.restore_records()).replay()
        assert path.read_bytes() == first_model
    finally:
        owner.close()
