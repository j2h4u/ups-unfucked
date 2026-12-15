"""Regression tests for the login-shell UPS status line."""

import os
import subprocess
from pathlib import Path

import pytest

MOTD = Path(__file__).parents[1] / "scripts" / "motd" / "51-ups-health.sh"


def test_motd_prints_live_ups_summary(tmp_path: Path) -> None:
    upsc = tmp_path / "upsc"
    upsc.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' 'battery.charge: 100' "
        "'battery.runtime: 2848' 'ups.load: 15' 'ups.status: OL'\n"
    )
    upsc.chmod(0o755)
    environment = os.environ | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "UPS_NUT_ADDRESS": "fixture@localhost",
    }

    result = subprocess.run(
        ["bash", str(MOTD)],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )

    assert result.returncode == 0
    assert "UPS: Online" in result.stdout
    assert "charge 100%" in result.stdout
    assert "runtime 47m" in result.stdout
    assert "load 15%" in result.stdout
    assert "health" not in result.stdout


def test_motd_replaces_discharge_runtime_with_recharge_eta(tmp_path: Path) -> None:
    upsc = tmp_path / "upsc"
    upsc.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' 'battery.charge: 31' 'battery.runtime:' "
        "'battery.recharge.runtime: 12300' 'ups.load: 26' 'ups.status: OL' "
        "'ups.raw.status: OL CHRG'\n"
    )
    upsc.chmod(0o755)
    environment = os.environ | {
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
        "UPS_NUT_ADDRESS": "fixture@localhost",
    }

    result = subprocess.run(
        ["bash", str(MOTD)],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )

    assert result.returncode == 0
    assert "charge 31%" in result.stdout
    assert "full in ~3h25m" in result.stdout
    assert "runtime" not in result.stdout


@pytest.mark.parametrize(
    ("status", "raw_status", "label", "detail"),
    [
        ("OB DISCHRG", "OB DISCHRG", "On Battery", "runtime 47m"),
        ("OB DISCHRG LB", "OB DISCHRG LB", "On Battery", "runtime 47m"),
        ("OL", "OL CHRG", "Online", "full in ~3h25m"),
        ("OL", "CHRG OL", "Online", "full in ~3h25m"),
        ("OB\tDISCHRG", "OB\tDISCHRG", "On Battery", "runtime 47m"),
        ("OL", "OL\tCHRG", "Online", "full in ~3h25m"),
        ("  OB  DISCHRG  ", "  OB  DISCHRG  ", "On Battery", "runtime 47m"),
        ("CAL", "CAL DISCHRG", "CAL", "runtime 47m"),
        ("OB DISCHRG", "OB CHRG", "On Battery", "runtime 47m"),
        ("OL", "OL OB CHRG", "Online", "runtime 47m"),
        ("OL", "OL CAL CHRG", "Online", "runtime 47m"),
        ("OL", "OL CHRG DISCHRG", "Online", "runtime 47m"),
    ],
)
def test_motd_matches_complete_status_tokens(
    tmp_path: Path, status: str, raw_status: str, label: str, detail: str
) -> None:
    upsc = tmp_path / "upsc"
    upsc.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' 'battery.charge: 31' 'battery.runtime: 2848' "
        "'battery.recharge.runtime: 12300' 'ups.load: 26' "
        f"'ups.status: {status}' 'ups.raw.status: {raw_status}'\n"
    )
    upsc.chmod(0o755)
    result = subprocess.run(
        ["bash", str(MOTD)],
        capture_output=True,
        text=True,
        env=os.environ | {"PATH": f"{tmp_path}:{os.environ['PATH']}"},
        check=False,
    )
    assert result.returncode == 0
    assert f"UPS: {label}" in result.stdout
    assert detail in result.stdout
    if "runtime" in detail:
        assert "charging" not in result.stdout
        assert "full in" not in result.stdout


@pytest.mark.parametrize(
    "safety_field",
    [
        "ups.safety.freshness: stale_failed",
        "ups.safety.event_class: unknown",
        "ups.safety.lb_source: telemetry_loss",
    ],
)
def test_motd_reports_unavailable_for_lost_telemetry(tmp_path: Path, safety_field: str) -> None:
    upsc = tmp_path / "upsc"
    upsc.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%s\\n' 'battery.charge: 0' 'battery.runtime: 0' "
        "'ups.load: 0' 'ups.status: OB DISCHRG LB' 'ups.raw.status: OL CHRG' "
        f"'{safety_field}'\n"
    )
    upsc.chmod(0o755)
    result = subprocess.run(
        ["bash", str(MOTD)],
        capture_output=True,
        text=True,
        env=os.environ | {"PATH": f"{tmp_path}:{os.environ['PATH']}"},
        check=False,
    )
    assert result.returncode == 0
    assert "UPS: unavailable" in result.stdout
    assert all(text not in result.stdout for text in ("On Battery", "charging", "0%"))
