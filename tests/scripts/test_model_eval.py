import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts import model_eval
from src.adapters.minimal_event_file import TelemetrySample, encode
from src.adapters.model_state_schema import canonical_json, fresh_target_state
from src.battery_math.lut import LutPoint
from src.battery_math.peukert import PeukertParameters, runtime_minutes
from src.domain.model_feedback import IRObservation
from src.domain.values import FrozenModelSnapshot
from tests.telemetry_sample import sample


def test_project_uses_load_compensated_voltage_and_peukert() -> None:
    snapshot = FrozenModelSnapshot(
        rated_capacity_ah=20.0,
        nominal_voltage_v=12.0,
        nominal_power_watts=120.0,
        peukert_exponent=1.2,
        ir_k_v_per_pp=0.02,
        ir_reference_load_percent=0.0,
        lut=(LutPoint(14.0, 1.0), LutPoint(12.0, 0.0)),
    )
    # One amp equals the 20-hour rated current: five minutes uses 1/240 of capacity.
    assert model_eval.project(12.8, 10.0, 0.02, snapshot) == pytest.approx(12.8 - 2.0 / 240.0)


def _load_pair(loads: tuple[float, float, float, float, float]) -> model_eval.Pair:
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = tuple(
        sample(
            (start + timedelta(seconds=second)).isoformat().replace("+00:00", "Z"),
            voltage,
            80.0,
            1000.0,
            load,
            0.0,
            230.0,
            "OB",
        )
        for second, voltage, load in zip(
            (0, 60, 90, 180, 360), (12.8, 12.8, 12.8, 12.8, 12.0), loads, strict=True
        )
    )
    return model_eval.Pair(start, start + timedelta(seconds=370), rows[1], rows[-1], rows)


def _snapshot() -> FrozenModelSnapshot:
    return FrozenModelSnapshot(
        rated_capacity_ah=20.0,
        nominal_voltage_v=12.0,
        nominal_power_watts=120.0,
        peukert_exponent=1.2,
        ir_k_v_per_pp=0.02,
        ir_reference_load_percent=0.0,
        lut=(LutPoint(14.0, 1.0), LutPoint(12.0, 0.0)),
    )


def test_replay_integrates_left_load_over_unequal_intervals_and_uses_target_sag() -> None:
    snapshot = _snapshot()
    pair = _load_pair((10.0, 10.0, 20.0, 40.0, 30.0))
    parameters = PeukertParameters(20.0, 1.2, 12.0, 120.0)
    used = sum(
        seconds / 60 / runtime_minutes(1.0, load, parameters)
        for seconds, load in ((30, 10.0), (90, 20.0), (180, 40.0))
    )
    expected_voltage = 12.0 + 2.0 * (0.5 - used) - 0.02 * 30.0
    assert model_eval._errors(pair, snapshot, 0.02, "replay") == pytest.approx(
        abs(expected_voltage - 12.0)
    )


def test_replay_ignores_samples_after_target() -> None:
    pair = _load_pair((10.0, 10.0, 20.0, 40.0, 30.0))
    later = {**pair.target, "at": "2026-01-01T00:06:10Z", "load_pct": 90.0}
    extended = model_eval.Pair(
        pair.start, pair.end, pair.origin, pair.target, (*pair.samples, later)
    )
    assert model_eval._errors(extended, _snapshot(), 0.02, "replay") == model_eval._errors(
        pair, _snapshot(), 0.02, "replay"
    )


def test_minimum_windows_train_only_after_event_and_capture_dip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pair = _load_pair((10.0, 10.0, 20.0, 40.0, 30.0))
    dip = {**pair.samples[3], "battery_v": 11.0}
    second_origin = {**pair.origin, "at": "2026-01-01T00:02:00Z"}
    later = {**pair.target, "at": "2026-01-01T00:07:00Z"}
    pair = model_eval.Pair(
        pair.start,
        pair.end,
        pair.origin,
        pair.target,
        (*pair.samples[:3], second_origin, dip, pair.target, later),
    )
    seen: list[int] = []

    def prediction(history, training):
        seen.append(len(training))
        return 12.0 if training else None

    monkeypatch.setattr(model_eval, "predict", prediction)
    report = model_eval._minimum_report([pair, pair], _snapshot())
    assert seen == [0, 0, 2, 2]
    assert "equal-event MAE=1.000" in report[1]


def test_causal_forecast_does_not_use_future_load() -> None:
    snapshot = _snapshot()
    original = _load_pair((10.0, 10.0, 20.0, 40.0, 30.0))
    changed_future = _load_pair((10.0, 10.0, 80.0, 70.0, 90.0))
    assert model_eval._errors(original, snapshot, 0.02, "causal") == pytest.approx(
        model_eval._errors(changed_future, snapshot, 0.02, "causal")
    )


def test_causal_uses_first_minute_load_even_when_origin_load_changes() -> None:
    snapshot = _snapshot()
    pair = _load_pair((10.0, 30.0, 80.0, 70.0, 90.0))
    intermediate: TelemetrySample = {
        **pair.samples[0],
        "at": "2026-01-01T00:00:10Z",
        "load_pct": 20.0,
    }
    pair = model_eval.Pair(
        pair.start,
        pair.end,
        pair.origin,
        pair.target,
        (pair.samples[0], intermediate, *pair.samples[1:]),
    )
    parameters = PeukertParameters(20.0, 1.2, 12.0, 120.0)
    used = 5.0 * (
        10 / 60 / runtime_minutes(1.0, 10.0, parameters)
        + 50 / 60 / runtime_minutes(1.0, 20.0, parameters)
    )
    expected_voltage = 12.0 + 2.0 * (0.7 - used) - 0.02 * (10 * 10 + 50 * 20) / 60
    assert model_eval._errors(pair, snapshot, 0.02, "causal") == pytest.approx(
        abs(expected_voltage - 12.0)
    )


def test_all_load_modes_match_for_constant_load() -> None:
    pair = _load_pair((20.0, 20.0, 20.0, 20.0, 20.0))
    snapshot = _snapshot()
    constant = model_eval._errors(pair, snapshot, 0.02, "constant")
    assert model_eval._errors(pair, snapshot, 0.02, "causal") == pytest.approx(constant)
    assert model_eval._errors(pair, snapshot, 0.02, "replay") == pytest.approx(constant)


def _write_state(path: Path, episodes: list[tuple[str, list[tuple[int, float]], bool]]) -> None:
    (path / "model.json").write_text(canonical_json(fresh_target_state()))
    rows = []
    history = []
    for day, points, closed in episodes:
        start = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
        for second, voltage in points:
            at = (start + timedelta(seconds=second)).isoformat().replace("+00:00", "Z")
            rows.append(sample(at, voltage, 80.0, 1000.0, 20.0, 0.0, 230.0, "OB"))
        if closed:
            at = (start + timedelta(seconds=points[-1][0] + 10)).isoformat().replace("+00:00", "Z")
            rows.append(sample(at, 13.0, 80.0, 1000.0, 20.0, 230.0, 230.0, "OL"))
        history.append({"at": start.isoformat().replace("+00:00", "Z"), "kind": "blackout"})
    (path / "telemetry.jsonl").write_bytes(b"".join(encode(row) for row in rows))
    (path / "history.jsonl").write_text("".join(json.dumps(row) + "\n" for row in history))


def test_evaluate_does_not_modify_or_create_state_files(tmp_path: Path) -> None:
    _write_state(tmp_path, [("2026-01-01", _points(), True)])
    before = {p.name: p.read_bytes() for p in tmp_path.iterdir()}
    model_eval.evaluate(tmp_path)
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == before


def _points(end_voltage: float = 12.6) -> list[tuple[int, float]]:
    return [(second, end_voltage if second >= 360 else 12.8) for second in range(0, 371, 10)]


def test_held_out_target_does_not_affect_its_fitted_coefficient(tmp_path: Path) -> None:
    episodes = [("2026-01-01", _points(), True), ("2026-01-02", _points(), True)]
    _write_state(tmp_path, episodes)
    first = model_eval.evaluate(tmp_path)
    episodes[1] = ("2026-01-02", _points(11.8), True)
    _write_state(tmp_path, episodes)
    second = model_eval.evaluate(tmp_path)

    def constant_event(report: str) -> tuple[str, str]:
        lines = report.splitlines()
        index = next(i for i, line in enumerate(lines) if line.startswith("2026-01-02"))
        return lines[index], lines[index + 1]

    first_context, first_event = constant_event(first)
    second_context, second_event = constant_event(second)
    assert " k=0.005 " in first_event
    assert " k=0.005 " in second_event
    assert first_context != second_context
    assert "training only" in first
    assert "Common held-out events: 1" in first
    assert "elapsed=300s" in first_context

    episodes[0] = ("2026-01-01", _points(12.36), True)
    _write_state(tmp_path, episodes)
    retrained = model_eval.evaluate(tmp_path)
    _, retrained_event = constant_event(retrained)
    assert " k=0.030 " in retrained_event
    fitted_error = retrained_event.split(" fitted=")[1].split()[0]
    previous_error = second_event.split(" fitted=")[1].split()[0]
    assert fitted_error != previous_error
    lines = retrained.splitlines()
    aggregate_index = next(i for i, line in enumerate(lines) if line.startswith("Common held-out"))
    aggregate = lines[aggregate_index + 1]
    assert aggregate.split(" fitted=")[1].split()[0] == fitted_error


def test_excludes_gaps_self_tests_and_unclosed_episodes(tmp_path: Path) -> None:
    episodes = [
        ("2026-01-01", _points(), True),
        ("2026-01-02", [(0, 12.8), (60, 12.7), (360, 12.6)], True),
        ("2026-01-03", _points(), True),
        ("2026-01-04", _points(), False),
    ]
    _write_state(tmp_path, episodes)
    history = tmp_path / "history.jsonl"
    history.write_text(
        history.read_text().replace(
            '"2026-01-03T00:00:00Z", "kind": "blackout"',
            '"2026-01-03T00:00:00Z", "kind": "self_test"',
        )
    )

    report = model_eval.evaluate(tmp_path)
    assert "Eligible closed blackouts: 1" in report
    assert "Insufficient data" in report


def test_same_timestamp_on_last_battery_sample_and_restore(tmp_path: Path) -> None:
    _write_state(tmp_path, [("2026-01-01", _points(), True)])
    path = tmp_path / "telemetry.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[-1]["at"] = rows[-2]["at"]
    path.write_bytes(b"".join(encode(row) for row in rows))
    assert "Eligible closed blackouts: 1" in model_eval.evaluate(tmp_path)


def test_pooled_uses_short_closed_events_and_only_past_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_state(
        tmp_path,
        [
            ("2026-01-01", [(0, 12.8), (10, 12.7)], True),
            ("2026-01-02", _points(), True),
            ("2026-01-03", _points(), True),
        ],
    )
    seen: list[tuple[str, ...]] = []

    def extract(rows: list[model_eval.LearningEvidence]) -> IRObservation:
        assert rows[-1].status == "OL"
        at = str(rows[0].time)
        return IRObservation(at, 0.02, at, 0.001, "test")

    def pooled(rows: list[IRObservation]) -> float | None:
        seen.append(tuple(row.event_at for row in rows))
        return 0.02 if rows else None

    monkeypatch.setattr(model_eval, "extract_ir_observation", extract)
    monkeypatch.setattr(model_eval, "pooled_ir_estimate", pooled)
    report = model_eval.evaluate(tmp_path)
    assert "3 episodes with evidence" in report
    assert "Pooled held-out events: 2; constant" in report
    assert "Pooled held-out events: 2; replay" in report
    assert [len(rows) for rows in seen] == [3, 1, 2]


def test_pooled_skips_unsupported_coefficients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_state(tmp_path, [("2026-01-01", _points(), True)])
    monkeypatch.setattr(model_eval, "pooled_ir_estimate", lambda _: 0.1)
    report = model_eval.evaluate(tmp_path)
    assert "unsupported k" in report
    assert "Pooled held-out events: 0; constant" in report
