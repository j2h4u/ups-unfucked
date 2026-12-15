"""Replay and provenance helpers for battery model feedback."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from src.domain.model_feedback import (
    IRObservation,
    ModelFeedbackProposal,
    extract_ir_observation,
    propose_ir_cohort_feedback,
)
from src.domain.time import utc_second
from src.domain.values import FrozenModelSnapshot, confirmed_outage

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
    records: Sequence[Mapping[str, object]]
    observations: Sequence[Mapping[str, object]]


def plan_ir_feedback(
    episode: Sequence[Mapping[str, object]],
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
        and kind != "blackout"
        and not any(confirmed_outage(row.get("status"), row.get("input_v")) for row in episode)
    ):
        return "unresolved_provenance"
    observation = None
    if kind != "ir_observation":
        observation = extract_ir_observation(episode, event_at=event_at)
        if observation is None:
            return None
    eligible = [item for item in evidence.observations if str(item["event_at"]) <= event_at]
    proposal = propose_ir_cohort_feedback(eligible, observation, snapshot)
    return FeedbackPlan(event_at, observation, proposal)


def closed_episodes(
    records: Sequence[Mapping[str, object]],
) -> tuple[tuple[dict[str, object], ...], ...]:
    completed: list[tuple[dict[str, object], ...]] = []
    active: list[dict[str, object]] | None = None
    for record in records:
        flags = str(record.get("status", "")).split()
        if "OB" in flags or "CAL" in flags:
            active = active or []
            active.append(dict(record))
        elif active is not None and "OL" in flags:
            active.append(dict(record))
            completed.append(tuple(active))
            active = None
    return tuple(completed)


def event_start(records: Sequence[Mapping[str, object]]) -> str | None:
    for record in records:
        flags = str(record.get("status", "")).split()
        at = record.get("at")
        if ("OB" in flags or "CAL" in flags) and isinstance(at, str):
            return at
    return None


def ambiguous_attempt(
    event_at: str, attempts: Sequence[str], records: Sequence[Mapping[str, object]], window_s: float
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
        isinstance(row.get("at"), str)
        and attempt < utc_second(str(row["at"])) < event_at
        and "OL" in str(row.get("status", "")).split()
        and not {"OB", "CAL"}.intersection(str(row.get("status", "")).split())
        for row in records
    )
