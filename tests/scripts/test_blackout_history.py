import importlib.util
from pathlib import Path

import pytest

from src.adapters.minimal_event_file import encode, sample


def _script():
    path = Path(__file__).parents[2] / "scripts" / "blackout-history.py"
    spec = importlib.util.spec_from_file_location("blackout_history", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _row(at: str, status: str, battery_pct: float) -> dict[str, object]:
    return sample(
        at, 13.3, battery_pct, 600.0, 20.0, 0.0 if "OB" in status else 230.0, 230.0, status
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
        ("2026-01-01T00:00:00Z", "2026-01-01T00:00:01Z", "blackout"),
        ("2026-01-02T00:00:00Z", "2026-01-02T00:00:01Z", "unknown"),
        ("2026-01-03T00:00:00Z", None, "blackout"),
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
        ("2026-01-01T23:59:59Z", "2026-01-02T00:00:00Z", "blackout"),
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


@pytest.mark.parametrize("missing", ["telemetry.jsonl", "history.jsonl"])
def test_missing_journal_is_not_reported_as_empty_history(
    tmp_path: Path, capsys, missing: str
) -> None:
    module = _script()
    _write(tmp_path, [_row("2026-01-01T00:00:00Z", "OL", 100.0)])
    (tmp_path / "history.jsonl").write_text("")
    (tmp_path / missing).unlink()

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
    assert "Natural blackouts: 0" in output
    assert "unclassified discharge" in output
    assert "mains loss" not in output
