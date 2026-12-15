"""Proposal-only learning from independent natural-blackout observations.

The monitor extracts one IR regression observation from a closed natural event
and persists it. Only a later cohort of independent observations can produce
a bounded proposal. A single noisy, quantized voltage sample must never mutate
the model.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, TypeGuard

from src.domain.values import MAX_IR_K, MIN_IR_K, FrozenModelSnapshot, status_flags

_MAX_STEP = 0.002
_MIN_PROPOSAL_DECREMENT = 0.001
_MAX_GAP_S = 15.0
_MAX_COHORT_SPREAD_K = 0.0015
_MAX_OBSERVATION_UNCERTAINTY_K = 0.0035
_VOLTAGE_QUANTUM_HALF_V = 0.05


@dataclass(frozen=True, slots=True)
class IRObservation:
    """A persisted, non-mutating estimate from one blackout event.

    ``uncertainty`` is a quantization-resolution proxy in ``k`` units.
    """

    event_at: str
    estimate: float
    evidence_at: str
    uncertainty: float
    reason: str


@dataclass(frozen=True, slots=True)
class ModelFeedbackProposal:
    """One bounded proposal; applying it belongs to the model owner."""

    to_value: float
    reason: str
    evidence_at: str


RawSample = tuple[datetime, float, float]


@dataclass(frozen=True, slots=True)
class LearningEvidence:
    """Physical readings needed to assess IR, without a wire schema."""

    time: object
    voltage: object
    load: object
    status: object


def extract_ir_observation(
    rows: Sequence[LearningEvidence],
    *,
    event_at: str | None = None,
) -> IRObservation | None:
    """Extract one IR candidate without proposing or mutating a model.

    Use all valid adjacent readings in a closed natural OB interval, without
    selecting transitions by their measured voltage or load direction.
    """

    event = _natural_event(rows)
    if event is None:
        return None
    candidate = _regression(event)
    if candidate is None:
        return None
    estimate, evidence, uncertainty = candidate
    first_at = next(
        (_normalize_timestamp(row.time) for row in rows if _is_ob(row) and not _is_cal(row)), None
    )
    normalized_event_at = _normalize_timestamp(event_at) if event_at is not None else first_at
    if normalized_event_at is None:
        return None
    return IRObservation(
        event_at=normalized_event_at,
        estimate=estimate,
        evidence_at=evidence,
        uncertainty=uncertainty,
        reason=(
            "natural blackout: pooled adjacent load and voltage differences "
            "provide an independent IR observation"
        ),
    )


def propose_ir_cohort_feedback(
    saved_observations: Sequence[IRObservation | Mapping[str, Any]],
    new_observation: IRObservation | Mapping[str, Any] | None,
    snapshot: FrozenModelSnapshot,
) -> ModelFeedbackProposal | None:
    """Return one bounded IR proposal from saved observations plus a new one.

    All independent observations contribute to a pooled estimate. Application
    requires sufficient resolution and stable leave-one-event-out estimates.
    A proposal is downward-only and capped at 0.002 k per cohort.
    """

    if not _valid_snapshot(snapshot):
        return None
    observations = _unique_observations(saved_observations, new_observation)
    if len(observations) < 3:
        return None
    target = pooled_ir_estimate(observations)
    if target is None or not MIN_IR_K <= target <= MAX_IR_K:
        return None
    if not _stable_cohort(observations):
        return None
    current = snapshot.ir_k_v_per_pp
    decrement = current - target
    if decrement < _MIN_PROPOSAL_DECREMENT:
        return None
    bounded_target = max(current - _MAX_STEP, target)
    evidence_at = max(item.evidence_at for item in observations)
    return ModelFeedbackProposal(
        to_value=bounded_target,
        evidence_at=evidence_at,
        reason=(
            "cohort of independent natural blackout IR observations: pooled estimate "
            "supports a bounded downward correction"
        ),
    )


def pooled_ir_estimate(observations: Sequence[IRObservation]) -> float | None:
    """Pool event slopes in proportion to their load-difference information."""
    if not observations or any(
        not _finite_number(item.estimate) or not _valid_uncertainty(item.uncertainty)
        for item in observations
    ):
        return None
    scale = min(item.uncertainty for item in observations)
    weights = tuple((scale / item.uncertainty) ** 2 for item in observations)
    estimate = sum(
        item.estimate * weight for item, weight in zip(observations, weights, strict=True)
    ) / sum(weights)
    return estimate if math.isfinite(estimate) else None


def _pooled_uncertainty(observations: Sequence[IRObservation]) -> float:
    scale = min(item.uncertainty for item in observations)
    return scale / math.sqrt(sum((scale / item.uncertainty) ** 2 for item in observations))


def _stable_cohort(observations: tuple[IRObservation, ...]) -> bool:
    if _pooled_uncertainty(observations) > _MAX_OBSERVATION_UNCERTAINTY_K:
        return False
    leave_one_out = tuple(
        pooled_ir_estimate(observations[:index] + observations[index + 1 :])
        for index in range(len(observations))
    )
    values = tuple(value for value in leave_one_out if value is not None)
    return len(values) == len(observations) and max(values) - min(values) <= _MAX_COHORT_SPREAD_K


def _unique_observations(
    saved: Sequence[IRObservation | Mapping[str, Any]],
    new: IRObservation | Mapping[str, Any] | None,
) -> tuple[IRObservation, ...]:
    unique: dict[str, IRObservation] = {}
    candidates = (*saved, new) if new is not None else saved
    for candidate in candidates:
        observation = _coerce_observation(candidate)
        if observation is not None:
            unique.setdefault(observation.event_at, observation)
    return tuple(unique.values())


def _coerce_observation(value: IRObservation | Mapping[str, Any]) -> IRObservation | None:
    if isinstance(value, IRObservation):
        candidate = value
    elif isinstance(value, Mapping):
        event_at = _normalize_timestamp(value.get("event_at"))
        evidence_at = _normalize_timestamp(value.get("evidence_at"))
        estimate = value.get("estimate")
        uncertainty = value.get("uncertainty")
        reason = value.get("reason")
        if (
            event_at is None
            or evidence_at is None
            or not _finite_number(estimate)
            or not _finite_number(uncertainty)
            or not isinstance(reason, str)
        ):
            return None
        candidate = IRObservation(
            event_at=event_at,
            estimate=float(estimate),
            evidence_at=evidence_at,
            uncertainty=float(uncertainty),
            reason=reason,
        )
    else:
        return None
    event_at = _normalize_timestamp(candidate.event_at)
    evidence_at = _normalize_timestamp(candidate.evidence_at)
    if event_at is None or evidence_at is None:
        return None
    if not _finite_number(candidate.estimate) or not _valid_uncertainty(candidate.uncertainty):
        return None
    if not candidate.reason:
        return None
    return IRObservation(
        event_at=event_at,
        estimate=float(candidate.estimate),
        evidence_at=evidence_at,
        uncertainty=float(candidate.uncertainty),
        reason=candidate.reason,
    )


def _natural_event(rows: Sequence[LearningEvidence]) -> list[RawSample | None] | None:
    start = next(
        (index for index, row in enumerate(rows) if _is_ob(row) and not _is_cal(row)), None
    )
    if start is None:
        return None
    end = next(
        (
            index
            for index in range(start + 1, len(rows))
            if not _is_ob(rows[index]) and not _is_cal(rows[index])
        ),
        None,
    )
    if end is None or "OL" not in status_flags(rows[end].status):
        return None
    return [None if _is_cal(row) else _raw_sample(row) for row in rows[start:end]]


def _regression(event: list[RawSample | None]) -> tuple[float, str, float] | None:
    sxx = sxy = 0.0
    evidence: datetime | None = None
    for previous, current in zip(event, event[1:], strict=False):
        if previous is None or current is None or not _contiguous((previous, current)):
            continue
        delta_load = current[2] - previous[2]
        sxx += delta_load * delta_load
        sxy += delta_load * (previous[1] - current[1])
        evidence = current[0]
    if sxx == 0.0 or evidence is None:
        return None
    return (
        sxy / sxx,
        evidence.isoformat(timespec="seconds").replace("+00:00", "Z"),
        _VOLTAGE_QUANTUM_HALF_V / math.sqrt(sxx),
    )


def _raw_sample(row: LearningEvidence) -> RawSample | None:
    timestamp = _parse_timestamp(row.time)
    voltage = row.voltage
    load = row.load
    if timestamp is None or not _finite_number(voltage) or not _finite_number(load):
        return None
    voltage = float(voltage)
    load = float(load)
    if not (8.0 <= voltage <= 15.0 and 0.0 <= load <= 100.0):
        return None
    return timestamp, voltage, load


def _finite_number(value: object) -> TypeGuard[int | float]:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _valid_snapshot(snapshot: FrozenModelSnapshot) -> bool:
    value = snapshot.ir_k_v_per_pp
    return _finite_number(value) and MIN_IR_K <= value <= MAX_IR_K


def _valid_uncertainty(value: object) -> bool:
    return _finite_number(value) and value > 0.0


def _contiguous(points: tuple[RawSample, ...]) -> bool:
    return all(
        0.0 < (current[0] - previous[0]).total_seconds() <= _MAX_GAP_S
        for previous, current in zip(points, points[1:], strict=False)
    )


def _parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if timestamp.tzinfo is None:
        return None
    return timestamp.astimezone(timezone.utc)


def _normalize_timestamp(value: object) -> str | None:
    timestamp = _parse_timestamp(value)
    return timestamp.isoformat(timespec="seconds").replace("+00:00", "Z") if timestamp else None


def _is_ob(row: LearningEvidence) -> bool:
    return "OB" in status_flags(row.status)


def _is_cal(row: LearningEvidence) -> bool:
    return "CAL" in status_flags(row.status)
