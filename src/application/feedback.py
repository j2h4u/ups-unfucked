"""Replay and provenance helpers for battery model feedback."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from src.domain.model_feedback import (
    IRObservation,
    LearningEvidence,
    ModelFeedbackProposal,
    extract_ir_observation,
    propose_ir_cohort_feedback,
)
from src.domain.time import utc_second
from src.domain.values import FrozenModelSnapshot, TrackingEvidence, confirmed_outage, status_flags

# Covers the 10-second command timeout and two seconds of polling margin.
QUICK_SELF_TEST_ATTRIBUTION_WINDOW_S = 12.0


@dataclass(frozen=True, slots=True)
class FeedbackPlan:
    event_at: str
    observation: IRObservation | None
    proposal: ModelFeedbackProposal | None


@dataclass(frozen=True, slots=True)
class FeedbackEvidence:
    event_kinds: Mapping[str, str]
    attempts: Sequence[str]
    records: Sequence[TrackingEvidence]
    observations: Sequence[Mapping[str, object]]


def plan_ir_feedback(
    episode: Sequence[TrackingEvidence],
    evidence: FeedbackEvidence,
    snapshot: FrozenModelSnapshot,
    attribution_window_s: float,
    *,
    provenance_confirmed: bool = False,
) -> FeedbackPlan | Literal["ambiguous_attempt", "unresolved_provenance"] | None:
    """Plan feedback from the current in-memory evidence, without effects."""
    raw_event_at = event_start(episode)
    if raw_event_at is None:
        return None
    event_at = utc_second(raw_event_at)
    kind = evidence.event_kinds.get(event_at)
    if kind in {"self_test", "model_update"}:
        return None
    if ambiguous_attempt(event_at, evidence.attempts, evidence.records, attribution_window_s):
        return "ambiguous_attempt"
    if (
        not provenance_confirmed
        and kind not in {"blackout", "ir_observation"}
        and not any(confirmed_outage(row.raw_status, row.input_voltage_v) for row in episode)
    ):
        return "unresolved_provenance"
    observation = None
    if kind != "ir_observation":
        observation = extract_ir_observation(learning_evidence(episode), event_at=event_at)
        if observation is None:
            return None
    eligible = [item for item in evidence.observations if str(item["event_at"]) <= event_at]
    proposal = propose_ir_cohort_feedback(eligible, observation, snapshot)
    return FeedbackPlan(event_at, observation, proposal)


def learning_evidence(rows: Sequence[TrackingEvidence]) -> tuple[LearningEvidence, ...]:
    """Project telemetry records into the readings used by model learning."""
    return tuple(
        LearningEvidence(row.timestamp, row.battery_voltage_v, row.load_percent, row.raw_status)
        for row in rows
    )


def closed_episodes(
    records: Sequence[TrackingEvidence],
) -> tuple[tuple[TrackingEvidence, ...], ...]:
    completed: list[tuple[TrackingEvidence, ...]] = []
    active: list[TrackingEvidence] | None = None
    for record in records:
        flags = status_flags(record.raw_status)
        if "OB" in flags or "CAL" in flags:
            active = active or []
            active.append(record)
        elif active is not None and "OL" in flags:
            active.append(record)
            completed.append(tuple(active))
            active = None
    return tuple(completed)


def event_start(records: Sequence[TrackingEvidence]) -> str | None:
    for record in records:
        flags = status_flags(record.raw_status)
        if "OB" in flags or "CAL" in flags:
            return record.timestamp
    return None


def ambiguous_attempt(
    event_at: str, attempts: Sequence[str], records: Sequence[TrackingEvidence], window_s: float
) -> bool:
    earlier = [at for at in attempts if at <= event_at]
    if not earlier:
        return False
    attempt = max(earlier)
    event_time = datetime.fromisoformat(event_at.replace("Z", "+00:00"))
    attempt_time = datetime.fromisoformat(attempt.replace("Z", "+00:00"))
    if (event_time - attempt_time).total_seconds() <= window_s:
        return True
    return not any(
        attempt < utc_second(row.timestamp) < event_at
        and "OL" in status_flags(row.raw_status)
        and not {"OB", "CAL"}.intersection(status_flags(row.raw_status))
        for row in records
    )
