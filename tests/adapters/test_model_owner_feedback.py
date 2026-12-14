"""Focused tests for the explicit model update boundary."""

import inspect
import json
from pathlib import Path

import pytest

from src.adapters import model_state_schema as schema
from src.adapters.model_owner import ModelOwner
from src.adapters.model_state_persistence import ModelStateFileError


def _owner(tmp_path: Path) -> ModelOwner:
    return ModelOwner.open_runtime(tmp_path / "model.json", create_if_missing=True)


def test_apply_feedback_persists_atomic_pair_and_refreshes_snapshot(
    tmp_path: Path, monkeypatch
) -> None:
    owner = _owner(tmp_path)
    try:
        writes = 0
        original_write = schema.files.atomic_write_model

        def count_write(*args, **kwargs):
            nonlocal writes
            writes += 1
            return original_write(*args, **kwargs)

        monkeypatch.setattr(schema.files, "atomic_write_model", count_write)
        changes = owner.apply_feedback(ir_k=0.012)

        assert changes == {
            "physics.ir_compensation.k_volts_per_percent": (0.015, 0.012),
        }
        assert writes == 1
        snapshot = owner.current_snapshot()
        assert snapshot.ir_k_v_per_pp == 0.012
        assert snapshot.peukert_exponent == schema.DEFAULT_PEUKERT_EXPONENT
        assert tuple((point.voltage_v, point.soc) for point in snapshot.lut) == schema.DEFAULT_LUT
        persisted, _ = schema.load_target_state(tmp_path / "model.json")
        assert set(persisted) == {"physics"}
        assert persisted["physics"]["ir_compensation"]["k_volts_per_percent"] == 0.012
    finally:
        owner.close()


def test_apply_feedback_has_no_legacy_receipt_alias() -> None:
    assert "receipt" not in inspect.signature(ModelOwner.apply_feedback).parameters


def test_apply_feedback_requires_lock_and_noop_does_not_write(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / "model.json"
    owner = ModelOwner(path, create_if_missing=True)
    with pytest.raises(ModelStateFileError, match="writer lock"):
        owner.apply_feedback(ir_k=0.012)

    owner = _owner(tmp_path)
    try:
        writes = 0

        def count_write(*_args, **_kwargs):
            nonlocal writes
            writes += 1

        monkeypatch.setattr("src.adapters.model_owner.files.atomic_write_model", count_write)
        assert owner.apply_feedback() == {}
        assert owner.apply_feedback(ir_k=0.015) == {}
        assert writes == 0
    finally:
        owner.close()


def test_apply_feedback_rejects_invalid_candidate_without_mutation(tmp_path: Path) -> None:
    owner = _owner(tmp_path)
    try:
        before = owner.current_snapshot()
        with pytest.raises(schema.TargetModelStateError):
            owner.apply_feedback(ir_k=float("nan"))
        assert owner.current_snapshot() == before
        persisted, _ = schema.load_target_state(tmp_path / "model.json")
        assert persisted["physics"]["ir_compensation"]["k_volts_per_percent"] == 0.015
    finally:
        owner.close()


@pytest.mark.parametrize("value", [1.0, 1e308, 0.004, 0.041])
def test_out_of_range_model_is_rejected_without_rewriting(tmp_path: Path, value: float) -> None:
    path = tmp_path / "model.json"
    original = json.dumps({"physics": {"ir_compensation": {"k_volts_per_percent": value}}}).encode()
    path.write_bytes(original)
    with pytest.raises(schema.TargetModelStateError, match="outside supported range"):
        ModelOwner(path)
    assert path.read_bytes() == original


@pytest.mark.parametrize("value", [0.005, 0.040])
def test_model_accepts_ir_range_endpoints(tmp_path: Path, value: float) -> None:
    path = tmp_path / "model.json"
    path.write_text(json.dumps({"physics": {"ir_compensation": {"k_volts_per_percent": value}}}))
    assert ModelOwner(path).current_snapshot().ir_k_v_per_pp == value


@pytest.mark.parametrize("value", [1.0, 1e308, 0.004, 0.041])
def test_out_of_range_direct_feedback_does_not_change_model(tmp_path: Path, value: float) -> None:
    owner = _owner(tmp_path)
    try:
        original = (tmp_path / "model.json").read_bytes()
        with pytest.raises(schema.TargetModelStateError, match="outside supported range"):
            owner.apply_feedback(ir_k=value)
        assert (tmp_path / "model.json").read_bytes() == original
    finally:
        owner.close()


def test_event_receipt_is_one_atomic_write_and_repeated_event_is_noop(tmp_path: Path) -> None:
    path = tmp_path / "model.json"
    receipt = {
        "event_at": "2026-08-22T00:00:00.999Z",
        "evidence_at": "2026-08-22T00:00:30.123Z",
        "reason": "natural blackout",
        "field_metadata": {
            "physics.ir_compensation.k_volts_per_percent": {
                "evidence_at": "2026-08-22T00:00:31.456Z",
                "reason": "curve evidence",
            }
        },
    }
    owner = ModelOwner.open_runtime(path, create_if_missing=True)
    try:
        assert owner.apply_feedback(ir_k=0.012, event_receipt=receipt) == {
            "physics.ir_compensation.k_volts_per_percent": (0.015, 0.012)
        }
        assert owner.apply_feedback(ir_k=0.010, event_receipt=receipt) == {}
        persisted, _ = schema.load_target_state(path)
        assert persisted["last_feedback"] == {
            "event_at": "2026-08-22T00:00:00Z",
            "evidence_at": "2026-08-22T00:00:30Z",
            "reason": "natural blackout",
            "changes": {
                "physics.ir_compensation.k_volts_per_percent": {
                    "from": 0.015,
                    "to": 0.012,
                    "delta": -0.003,
                    "evidence_at": "2026-08-22T00:00:31Z",
                    "reason": "curve evidence",
                }
            },
        }
    finally:
        owner.close()

    reopened = ModelOwner.open_runtime(path)
    try:
        assert reopened.apply_feedback(ir_k=0.010, event_receipt=receipt) == {}
    finally:
        reopened.close()
