from datetime import datetime, timedelta

import pytest

from src.adapters.telemetry_evidence import evidence_from_row
from src.application.feedback import FeedbackEvidence, plan_ir_feedback
from tests.domain.test_model_feedback import _observation, _rows, _snapshot


def _plan(episode, *, kinds=None, attempts=(), records=(), observations=()):
    return plan_ir_feedback(
        tuple(evidence_from_row(row) for row in episode),
        FeedbackEvidence(
            kinds or {}, attempts, tuple(evidence_from_row(row) for row in records), observations
        ),
        snapshot=_snapshot(),
        attribution_window_s=12,
    )


def test_plan_observation_and_proposal_without_future_evidence() -> None:
    event = "2026-08-22T00:00:00Z"
    first = _plan(_rows(delta_voltage=-0.24))
    assert first is not None
    assert first.event_at == event
    assert first.observation is not None
    assert first.proposal is None

    earlier = tuple(vars_for_observation(day) for day in (20, 21))
    plan = _plan(_rows(delta_voltage=-0.24), observations=earlier)
    assert plan is not None and plan.proposal is not None
    assert plan.proposal.to_value == pytest.approx(0.018)
    assert plan.observation is not None

    future = (vars_for_observation(23), vars_for_observation(24))
    plan = _plan(_rows(delta_voltage=-0.24), observations=future)
    assert plan is not None and plan.proposal is None


def vars_for_observation(day: int) -> dict[str, object]:
    observation = _observation(f"2026-08-{day}T00:00:00Z", 0.012)
    return {
        "event_at": observation.event_at,
        "estimate": observation.estimate,
        "evidence_at": observation.evidence_at,
        "uncertainty": observation.uncertainty,
        "reason": observation.reason,
    }


def test_replay_and_self_test_attribution() -> None:
    event = "2026-08-22T00:00:00Z"
    episode = _rows(delta_voltage=-0.24)
    assert _plan(episode, kinds={event: "self_test"}) is None
    assert _plan(episode, kinds={event: "model_update"}) is None
    previous = datetime.fromisoformat(event.replace("Z", "+00:00")) - timedelta(seconds=5)
    assert (
        _plan(episode, attempts=(previous.isoformat().replace("+00:00", "Z"),))
        == "ambiguous_attempt"
    )
    plan = _plan(episode, kinds={event: "ir_observation"})
    assert plan is not None and plan.observation is None and plan.proposal is None


def test_replay_recorded_observation_without_mains_proof() -> None:
    event = "2026-08-22T00:00:00Z"
    episode = [{key: value for key, value in row.items() if key != "input_v"} for row in _rows()]
    observations = tuple(vars_for_observation(day) for day in (20, 21, 22))

    assert _plan(episode) == "unresolved_provenance"
    plan = _plan(episode, kinds={event: "ir_observation"}, observations=observations)
    assert plan is not None and plan.observation is None and plan.proposal is not None
    assert plan.proposal.to_value == pytest.approx(0.018)
    assert _plan(episode, kinds={event: "self_test"}, observations=observations) is None
    assert (
        _plan(
            episode, kinds={event: "ir_observation"}, attempts=(event,), observations=observations
        )
        == "ambiguous_attempt"
    )
