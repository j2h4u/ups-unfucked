import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts import model_eval
from src.adapters.minimal_event_file import encode, sample
from src.adapters.model_state_schema import canonical_json, fresh_target_state
from src.battery_math.lut import LutPoint
from src.domain.values import FrozenModelSnapshot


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

    first_event = next(line for line in first.splitlines() if line.startswith("2026-01-02"))
    second_event = next(line for line in second.splitlines() if line.startswith("2026-01-02"))
    assert " k=0.005 " in first_event
    assert " k=0.005 " in second_event
    assert first_event != second_event
    assert "training only" in first
    assert "Common held-out events: 1" in first
    assert "elapsed=300s" in first_event

    episodes[0] = ("2026-01-01", _points(12.36), True)
    _write_state(tmp_path, episodes)
    retrained = model_eval.evaluate(tmp_path)
    retrained_event = next(line for line in retrained.splitlines() if line.startswith("2026-01-02"))
    assert " k=0.030 " in retrained_event
    fitted_error = retrained_event.split(" fitted=")[1].split()[0]
    previous_error = second_event.split(" fitted=")[1].split()[0]
    assert fitted_error != previous_error
    aggregate = next(line for line in retrained.splitlines() if line.startswith("Common held-out"))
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
