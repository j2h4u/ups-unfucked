import importlib.util
from pathlib import Path

import pytest

from src.adapters.minimal_event_file import encode
from tests.telemetry_sample import sample


def _script():
    path = Path(__file__).parents[2] / "scripts" / "blackout-history.py"
    spec = importlib.util.spec_from_file_location("blackout_history", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _row(at: str, status: str, battery_pct: float) -> dict[str, object]:
    return dict(
        sample(at, 13.3, battery_pct, 600.0, 20.0, 0.0 if "OB" in status else 230.0, 230.0, status)
    )


def _write(root: Path, rows: list[dict[str, object]]) -> Path:
    path = root / "telemetry.jsonl"
    path.write_bytes(b"".join(encode(row) for row in rows))
    return path


def test_year_counts_natural_restored_and_unfinished_including_cal(tmp_path: Path) -> None:
    module = _script()
    path = _write(
        tmp_path,
        [
            _row("2026-01-01T00:00:00Z", "OB DISCHRG", 40.0),
            _row("2026-01-01T00:00:01Z", "OL CHRG", 80.0),
            _row("2026-01-02T00:00:00Z", "OB CAL", 40.0),
            _row("2026-01-02T00:00:01Z", "OL", 100.0),
            _row("2026-01-03T00:00:00Z", "OB DISCHRG", 40.0),
        ],
    )

    start, end = module._period(module._parser().parse_args(["--year", "2026"]))

    assert module._episodes(path, start, end) == (
        ("2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z", "unknown"),
        ("2026-01-02T00:00:00Z", "2026-01-02T00:00:01Z", "unknown"),
        ("2026-01-03T00:00:00Z", None, "unknown"),
    )


def test_day_is_half_open_at_next_midnight(tmp_path: Path) -> None:
    module = _script()
    path = _write(
        tmp_path,
        [
            _row("2026-01-01T23:59:59Z", "OB DISCHRG", 40.0),
            _row("2026-01-02T00:00:00Z", "OL", 100.0),
            _row("2026-01-02T00:00:00Z", "OB DISCHRG", 40.0),
        ],
    )
    start, end = module._period(module._parser().parse_args(["--day", "2026-01-01"]))

    assert (end - start).total_seconds() == 86400
    assert module._episodes(path, start, end) == (
        ("2026-01-01T23:59:59Z", "2026-01-02T00:00:00Z", "unknown"),
    )


def test_mixed_battery_flags_precede_online_and_neutral_continues(tmp_path: Path) -> None:
    module = _script()
    path = _write(
        tmp_path,
        [
            _row("2026-01-01T00:00:00Z", "OL OB", 90.0),
            _row("2026-01-01T00:00:01Z", "UNKNOWN", 90.0),
            _row("2026-01-01T00:00:02Z", "OL", 90.0),
        ],
    )
    start, end = module._period(module._parser().parse_args(["--year", "2026"]))
    assert module._episodes(path, start, end) == (
        ("2026-01-01T00:00:00Z", "2026-01-01T00:00:02Z", "unknown"),
    )


def test_history_classification_overrides_ambiguous_raw_status(tmp_path: Path) -> None:
    module = _script()
    path = _write(
        tmp_path,
        [
            _row("2026-01-01T00:00:00Z", "OB DISCHRG", 90.0),
            _row("2026-01-01T00:00:01Z", "OL", 100.0),
            _row("2026-01-02T00:00:00Z", "OB CAL", 90.0),
            _row("2026-01-02T00:00:01Z", "OL", 100.0),
        ],
    )
    start, end = module._period(module._parser().parse_args(["--year", "2026"]))

    assert module._episodes(
        path,
        start,
        end,
        {
            "2026-01-01T00:00:00Z": "self_test",
            "2026-01-02T00:00:00Z": "blackout",
        },
    ) == (("2026-01-02T00:00:00Z", "2026-01-02T00:00:01Z", "blackout"),)


def test_malformed_row_fails_with_concise_error(tmp_path: Path, capsys) -> None:
    module = _script()
    path = tmp_path / "telemetry.jsonl"
    path.write_text("not-json\n")
    (tmp_path / "history.jsonl").write_text("")

    with pytest.raises(SystemExit, match="2"):
        module.main(["--state-dir", str(tmp_path), "--day", "2026-01-01"])

    assert "blackout-history:" in capsys.readouterr().err


def test_missing_telemetry_is_not_reported_as_empty_history(tmp_path: Path, capsys) -> None:
    module = _script()
    _write(tmp_path, [_row("2026-01-01T00:00:00Z", "OL", 100.0)])
    (tmp_path / "history.jsonl").write_text("")
    (tmp_path / "telemetry.jsonl").unlink()

    with pytest.raises(SystemExit, match="2"):
        module.main(["--state-dir", str(tmp_path), "--year", "2026"])
    assert "blackout-history:" in capsys.readouterr().err


def test_incomplete_history_is_rejected(tmp_path: Path, capsys) -> None:
    module = _script()
    (tmp_path / "history.jsonl").write_text('{"kind":"self_test_attempt"}')
    with pytest.raises(SystemExit, match="2"):
        module.main(["--state-dir", str(tmp_path), "--year", "2026"])
    assert "torn tail" in capsys.readouterr().err


def test_unknown_cal_and_attempt_are_not_blackouts(tmp_path: Path, capsys) -> None:
    module = _script()
    _write(
        tmp_path,
        [
            _row("2026-01-01T00:00:00Z", "CAL", 90.0),
            _row("2026-01-01T00:00:01Z", "OL", 100.0),
        ],
    )
    (tmp_path / "history.jsonl").write_text(
        '{"kind":"self_test_attempt","at":"2026-01-01T00:00:00Z"}\n'
    )
    module.main(["--state-dir", str(tmp_path), "--year", "2026"])
    output = capsys.readouterr().out
    assert "Recorded blackouts: 0" in output
    assert "unclassified discharge" in output
    assert "mains loss" not in output


def test_missing_history_reports_open_episode_as_unknown(tmp_path: Path, capsys) -> None:
    module = _script()
    _write(tmp_path, [_row("2026-01-01T00:00:00Z", "OB", 90.0)])
    module.main(["--state-dir", str(tmp_path), "--year", "2026"])
    output = capsys.readouterr().out
    assert "unclassified discharge" in output
    assert "not observed" in output
    assert "Classification history unavailable" in output


def test_recorded_blackout_is_retained_without_claiming_mains_loss(tmp_path: Path, capsys) -> None:
    module = _script()
    _write(
        tmp_path,
        [
            _row("2026-01-01T00:00:00Z", "CAL", 90.0),
            _row("2026-01-01T00:00:01Z", "OL", 100.0),
        ],
    )
    (tmp_path / "history.jsonl").write_text('{"kind":"blackout","at":"2026-01-01T00:00:00Z"}\n')
    module.main(["--state-dir", str(tmp_path), "--year", "2026"])
    output = capsys.readouterr().out
    assert "Recorded blackouts: 1" in output
    assert "recorded blackout" in output
    assert "mains loss" not in output


@pytest.mark.parametrize(
    "at",
    [None, 1, "invalid", "2026-01-01T00:00:00", "0001-01-01T00:00:00+01:00"],
)
def test_invalid_classification_timestamp_fails(tmp_path: Path, capsys, at) -> None:
    import json

    module = _script()
    (tmp_path / "history.jsonl").write_text(json.dumps({"kind": "blackout", "at": at}) + "\n")
    with pytest.raises(SystemExit, match="2"):
        module.main(["--state-dir", str(tmp_path), "--year", "2026"])
    assert "invalid timestamp" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("start", "end"),
    [
        ("0001-01-01T00:00:00+01:00", "2026-01-01T00:00:00Z"),
        ("2026-01-01T00:00:00Z", "9999-12-31T23:59:59-01:00"),
    ],
)
def test_out_of_range_explicit_utc_range_fails_concisely(
    tmp_path: Path, capsys, start: str, end: str
) -> None:
    module = _script()
    with pytest.raises(SystemExit, match="2"):
        module.main(["--state-dir", str(tmp_path), "--start", start, "--end", end])
    assert "blackout-history:" in capsys.readouterr().err


def test_missing_classification_timestamp_fails(tmp_path: Path, capsys) -> None:
    module = _script()
    (tmp_path / "history.jsonl").write_text('{"kind":"blackout"}\n')
    with pytest.raises(SystemExit, match="2"):
        module.main(["--state-dir", str(tmp_path), "--year", "2026"])
    assert "invalid timestamp" in capsys.readouterr().err


def test_fractional_raw_timestamp_matches_recorded_self_test(tmp_path: Path) -> None:
    module = _script()
    path = tmp_path / "telemetry.jsonl"
    row = _row("2026-01-01T00:00:00Z", "OB", 90.0)
    row["at"] = "2026-01-01T00:00:00.500Z"
    path.write_bytes(encode(row) + encode(_row("2026-01-01T00:00:01Z", "OL", 100.0)))
    (tmp_path / "history.jsonl").write_text('{"kind":"self_test","at":"2026-01-01T00:00:00Z"}\n')
    start, end = module._period(module._parser().parse_args(["--year", "2026"]))
    assert (
        module._episodes(path, start, end, module._classifications(tmp_path / "history.jsonl"))
        == ()
    )


def test_conflicting_classifications_are_not_silently_selected(tmp_path: Path) -> None:
    module = _script()
    path = tmp_path / "history.jsonl"
    path.write_text(
        '{"kind":"self_test","at":"2026-01-01T00:00:00Z"}\n'
        '{"kind":"blackout","at":"2026-01-01T00:00:00.500Z"}\n'
    )
    with pytest.raises(ValueError, match="conflicting classifications"):
        module._classifications(path)
