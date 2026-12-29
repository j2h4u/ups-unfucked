"""Exercise the CRAP gate against isolated coverage databases."""

import subprocess
import sys
from pathlib import Path

import pytest
from coverage import CoverageData

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_crap.py"


def run_gate(root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT)], cwd=root, capture_output=True, text=True, check=False
    )


@pytest.mark.parametrize("case", ["missing", "empty", "incomplete", "no_execution"])
def test_gate_rejects_missing_or_incomplete_coverage(tmp_path: Path, case: str) -> None:
    source = tmp_path / "src"
    source.mkdir()
    first = source / "first.py"
    first.write_text("def f():\n    return 1\n")
    if case == "empty":
        (tmp_path / ".coverage").touch()
    elif case in {"incomplete", "no_execution"}:
        data = CoverageData(basename=str(tmp_path / ".coverage"))
        data.add_lines({str(first): {1, 2} if case == "incomplete" else set()})
        data.write()
        if case == "incomplete":
            (source / "second.py").write_text("def g():\n    return 2\n")

    result = run_gate(tmp_path)
    assert result.returncode == 1
    assert "CRAP gate failed" in result.stdout


def test_gate_accepts_complete_coverage(tmp_path: Path) -> None:
    source = tmp_path / "src"
    source.mkdir()
    first = source / "first.py"
    first.write_text("def f():\n    return 1\n")
    data = CoverageData(basename=str(tmp_path / ".coverage"))
    data.add_lines({str(first): {1, 2}})
    data.write()

    result = run_gate(tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "CRAP gate passed" in result.stdout


def test_gate_rejects_offending_function(tmp_path: Path) -> None:
    source = tmp_path / "src"
    source.mkdir()
    first = source / "first.py"
    first.write_text("def f(x):\n    if x:\n        return 1\n    return 2\n")
    data = CoverageData(basename=str(tmp_path / ".coverage"))
    data.add_lines({str(first): {1}})
    data.write()

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--threshold", "1"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 1
    assert "first.py" in result.stdout
