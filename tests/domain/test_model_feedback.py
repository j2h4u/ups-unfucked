"""Focused tests for observation-first natural-blackout feedback."""

from datetime import datetime, timedelta, timezone

import pytest

from src.adapters.telemetry_evidence import evidence_from_row
from src.application.feedback import learning_evidence
from src.domain.model_feedback import (
    IRObservation,
    ModelFeedbackProposal,
    extract_ir_observation,
    pooled_ir_estimate,
    propose_ir_cohort_feedback,
)
from src.domain.values import FrozenModelSnapshot

_extract_ir_observation = extract_ir_observation


def extract_ir_observation(rows, **kwargs):
    return _extract_ir_observation(
        learning_evidence(tuple(evidence_from_row(row) for row in rows)), **kwargs
    )


def _snapshot(k: float = 0.020) -> FrozenModelSnapshot:
    from src.battery_math.lut import LutPoint

    return FrozenModelSnapshot(
        rated_capacity_ah=7.2,
        nominal_voltage_v=12.0,
        nominal_power_watts=510.0,
        peukert_exponent=1.2,
        ir_k_v_per_pp=k,
        ir_reference_load_percent=20.0,
        lut=(LutPoint(13.7, 1.0), LutPoint(10.8, 0.0)),
    )


def _rows(
    *,
    cadence_s: float = 1.0,
    delta_voltage: float = -0.4,
    delta_load: float = 20.0,
) -> list[dict[str, object]]:
    start = datetime(2026, 8, 22, tzinfo=timezone.utc)
    pre_points = 31 if cadence_s == 1.0 else 3
    post_points = pre_points
    rows: list[dict[str, object]] = [
        {
            "at": (start - timedelta(seconds=cadence_s)).isoformat().replace("+00:00", "Z"),
            "battery_v": 12.6,
            "load_pct": 20.0,
            "status": "OL",
        }
    ]
    for index in range(pre_points + post_points):
        after_step = index >= pre_points
        seconds = index * cadence_s
        baseline = 12.6 - 0.001 * seconds
        rows.append(
            {
                "at": (start + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z"),
                "battery_v": baseline + (delta_voltage if after_step else 0.0),
                "load_pct": 20.0 + (delta_load if after_step else 0.0),
                "input_v": 0.0,
                "status": "OB DISCHRG",
            }
        )
    rows.append(
        {
            "at": (start + timedelta(seconds=(pre_points + post_points) * cadence_s))
            .isoformat()
            .replace("+00:00", "Z"),
            "battery_v": 12.0,
            "load_pct": 40.0,
            "status": "OL CHRG",
        }
    )
    return rows


def _observation(event_at: str, estimate: float) -> IRObservation:
    return IRObservation(
        event_at=event_at,
        estimate=estimate,
        evidence_at=event_at,
        uncertainty=0.0025,
        reason="test observation",
    )


def test_one_observation_is_only_an_observation() -> None:
    observation = extract_ir_observation(_rows(), event_at="2026-08-22T00:00:00Z")

    assert isinstance(observation, IRObservation)
    assert propose_ir_cohort_feedback((), observation, _snapshot()) is None


def test_two_conflicting_observations_produce_no_proposal() -> None:
    observations = (
        _observation("2026-08-22T00:00:00Z", 0.017),
        _observation("2026-08-23T00:00:00Z", 0.022),
    )

    assert propose_ir_cohort_feedback(observations, None, _snapshot()) is None


def test_three_consistent_observations_are_pooled_and_bound_decrement() -> None:
    observations = (
        _observation("2026-08-22T00:00:00Z", 0.010),
        _observation("2026-08-23T00:00:00Z", 0.011),
    )
    new = _observation("2026-08-24T00:00:00Z", 0.0105)

    proposal = propose_ir_cohort_feedback(observations, new, _snapshot(0.020))

    assert isinstance(proposal, ModelFeedbackProposal)
    assert proposal.to_value == pytest.approx(0.018)
    assert proposal.evidence_at == "2026-08-24T00:00:00Z"


def test_replayed_event_does_not_count_twice() -> None:
    duplicate = _observation("2026-08-22T00:00:00Z", 0.010)
    saved = (duplicate, duplicate, _observation("2026-08-23T00:00:00Z", 0.010))

    assert propose_ir_cohort_feedback(saved, None, _snapshot()) is None


def test_old_conflict_contributes_to_pooled_cohort() -> None:
    observations = (
        _observation("2026-08-22T00:00:00Z", 0.018),
        _observation("2026-08-23T00:00:00Z", 0.010),
        _observation("2026-08-24T00:00:00Z", 0.011),
        _observation("2026-08-25T00:00:00Z", 0.0105),
    )
    assert propose_ir_cohort_feedback(observations[:3], None, _snapshot()) is None
    proposal = propose_ir_cohort_feedback(observations, None, _snapshot())
    assert proposal is None
    assert (
        propose_ir_cohort_feedback((*observations[1:], observations[0]), None, _snapshot())
        == proposal
    )


def test_new_conflict_blocks_cohort_even_if_older_events_agree() -> None:
    observations = tuple(
        _observation(f"2026-08-{day:02d}T00:00:00Z", estimate)
        for day, estimate in ((22, 0.010), (23, 0.010), (24, 0.010), (25, 0.018))
    )
    assert propose_ir_cohort_feedback(observations, None, _snapshot()) is None


def test_pooled_quantization_uncertainty_controls_proposal() -> None:
    observations = (
        _observation("2026-08-22T00:00:00Z", 0.010),
        _observation("2026-08-23T00:00:00Z", 0.010),
        _observation("2026-08-24T00:00:00Z", 0.010),
    )
    uncertain = tuple(
        IRObservation(item.event_at, item.estimate, item.evidence_at, 0.004, item.reason)
        for item in observations
    )

    assert propose_ir_cohort_feedback(uncertain[:2], uncertain[2], _snapshot()) is not None
    uncertain = tuple(
        IRObservation(item.event_at, item.estimate, item.evidence_at, 0.01, item.reason)
        for item in observations
    )
    assert propose_ir_cohort_feedback(uncertain[:2], uncertain[2], _snapshot()) is None


def test_extraction_includes_adjacent_voltage_change_at_each_cadence() -> None:
    one_second = extract_ir_observation(_rows(cadence_s=1.0))
    eleven_seconds = extract_ir_observation(_rows(cadence_s=11.0))

    assert one_second is not None
    assert eleven_seconds is not None
    assert one_second.estimate == pytest.approx(0.401 / 20)
    assert eleven_seconds.estimate == pytest.approx(0.411 / 20)


def test_gap_does_not_create_an_artificial_load_step() -> None:
    rows = _rows()
    for row in rows[32:]:
        moment = datetime.fromisoformat(str(row["at"]).replace("Z", "+00:00"))
        row["at"] = (moment + timedelta(seconds=20)).isoformat()
    assert extract_ir_observation(rows) is None


def test_small_voltage_change_is_retained_as_evidence() -> None:
    rows = _rows(delta_voltage=-0.1)

    observation = extract_ir_observation(rows)
    assert observation is not None
    assert observation.estimate == pytest.approx(0.101 / 20)


def test_pooled_estimate_weights_every_event_by_inverse_resolution_squared() -> None:
    first = _observation("2026-08-22T00:00:00Z", 0.01)
    second = IRObservation("2026-08-23T00:00:00Z", 0.02, first.evidence_at, 0.005, "test")
    estimate = pooled_ir_estimate((first, second))
    assert estimate is not None
    assert estimate == pytest.approx(0.012)


@pytest.mark.parametrize("voltage_change", [0.0, 0.1, -0.1])
def test_zero_and_opposite_voltage_responses_are_retained(voltage_change: float) -> None:
    observation = extract_ir_observation(_rows(delta_voltage=voltage_change))
    assert observation is not None
    assert observation.estimate == pytest.approx((0.001 - voltage_change) / 20)


def test_all_adjacent_changes_contribute_including_negative_response() -> None:
    rows = _rows(delta_voltage=-0.2, delta_load=10)
    for row in rows[33:-1]:
        row["load_pct"] = 40.0
        row["battery_v"] = float(row["battery_v"]) + 0.1
    observation = extract_ir_observation(rows)
    assert observation is not None
    assert observation.estimate == pytest.approx((10 * 0.201 + 10 * -0.099) / 200)
    assert observation.uncertainty == pytest.approx(0.05 / (200**0.5))


def test_low_battery_flag_does_not_discard_valid_ob_readings() -> None:
    rows = _rows(delta_voltage=-0.1, delta_load=10)
    for row in rows[1:-1]:
        row["status"] = "OB DISCHRG LB"
    observation = extract_ir_observation(rows)
    assert observation is not None
    assert observation.estimate == pytest.approx(0.101 / 10)


def test_calibration_after_outage_does_not_discard_outage_evidence() -> None:
    rows = _rows(delta_voltage=-0.1, delta_load=10)
    for row in rows[34:-1]:
        row.update(status="CAL DISCHRG", battery_v=10.0, load_pct=90.0)
    observation = extract_ir_observation(rows)
    assert observation is not None
    assert observation.estimate == pytest.approx(0.101 / 10)
    assert observation.uncertainty == pytest.approx(0.05 / 10)


def test_calibration_between_ob_samples_does_not_bridge_gap() -> None:
    rows = _rows(delta_voltage=-0.1, delta_load=10)
    rows[32]["status"] = "CAL DISCHRG"
    assert extract_ir_observation(rows) is None


def test_unknown_status_does_not_bridge_ob_samples() -> None:
    rows = _rows(delta_voltage=-0.1, delta_load=10)
    rows[32]["status"] = "UNKNOWN"
    assert extract_ir_observation(rows) is None
