"""Deterministic safety freshness and publication failure fixtures."""

from __future__ import annotations

import os
import signal
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from scripts import ups_rtc_watch as rtc
from src.adapters.atomic_cleanup import cleanup_atomic_publication
from src.application.episode_tracker import _sample
from src.application.publication_freshness import (
    PublicationFreshnessState,
    PublicationFreshnessTracker,
    telemetry_loss_grace_s,
)
from src.application.safety import (
    SafetyCalculation,
    SafetyInputs,
    calculate_safety,
)
from src.battery_math.lut import LutPoint
from src.domain.values import BlackoutKind, FrozenModelSnapshot, PhysicalObservation
from src.virtual_ups_exporter import (
    PollPublicationContext,
    RechargeEtaEstimator,
    SafetyPublicationError,
    VirtualUpsExporter,
    _atomic_write_text,
    _run_with_deadline,
)


def _snapshot() -> FrozenModelSnapshot:
    return FrozenModelSnapshot(
        7.2,
        12.0,
        510.0,
        1.2,
        0.012,
        0.0,
        (LutPoint(13.7, 1.0), LutPoint(10.8, 0.0)),
    )


def _observation(status: str = "OL", *, battery_pct: float | None = 100.0) -> PhysicalObservation:
    return PhysicalObservation(
        monotonic_ns=1_000_000_000,
        wall_time_utc=datetime(2026, 8, 16, tzinfo=timezone.utc),
        raw_status=status,
        battery_voltage_v=13.3,
        load_percent=20.0,
        input_voltage_v=230.0,
        battery_pct=battery_pct,
    )


def test_recharge_eta_waits_for_two_percent_then_uses_observed_slope() -> None:
    estimator = RechargeEtaEstimator()

    assert estimator.estimate_seconds(_observation("OL CHRG", battery_pct=31.0)) is None
    assert (
        estimator.estimate_seconds(
            replace(
                _observation("OL CHRG", battery_pct=32.0),
                wall_time_utc=datetime(2026, 8, 16, tzinfo=timezone.utc) + timedelta(seconds=180),
            )
        )
        is None
    )
    assert (
        estimator.estimate_seconds(
            replace(
                _observation("OL CHRG", battery_pct=33.0),
                wall_time_utc=datetime(2026, 8, 16, tzinfo=timezone.utc) + timedelta(seconds=360),
            )
        )
        == 12_060
    )


def test_recharge_eta_uses_durable_start_immediately_after_restart() -> None:
    started = _observation("OL CHRG", battery_pct=30.0)
    estimator = RechargeEtaEstimator(started.wall_time_utc, started.battery_pct)
    current = replace(
        _observation("OL CHRG", battery_pct=34.0),
        wall_time_utc=started.wall_time_utc + timedelta(minutes=12),
    )

    assert estimator.estimate_seconds(current) == 11_880


def test_recharge_eta_full_reading_ends_previous_cycle() -> None:
    started = _observation("OL CHRG", battery_pct=30.0)
    estimator = RechargeEtaEstimator(started.wall_time_utc, started.battery_pct)
    assert estimator.estimate_seconds(_observation("OL CHRG", battery_pct=100.0)) is None
    assert estimator.estimate_seconds(_observation("OL CHRG", battery_pct=95.0)) is None


def test_superseded_poll_interruption_resets_recharge_without_writing(tmp_path: Path) -> None:
    started = _observation("OL CHRG", battery_pct=30.0)
    output = tmp_path / "ups.dev"
    exporter = VirtualUpsExporter(virtual_ups_path=output, recharge_start=started)
    snapshot = _snapshot()
    calculation = calculate_safety(
        inputs=SafetyInputs(13.3, 20.0, BlackoutKind.ONLINE, 5), snapshot=snapshot
    )
    current = replace(
        _observation("OL CHRG", battery_pct=34.0),
        wall_time_utc=started.wall_time_utc + timedelta(minutes=12),
    )
    context = PollPublicationContext(current, snapshot, calculation, 1.0)
    exporter.publish(context)
    before = output.read_text()
    assert "battery.recharge.runtime: 11880\n" in before
    exporter.note_poll_interruption(_observation("OB"))
    assert output.read_text() == before
    exporter.publish(context)
    assert "battery.recharge.runtime: 0\n" in output.read_text()


def test_coalesced_recharge_boundary_starts_new_estimate(tmp_path: Path) -> None:
    start = _observation("OL CHRG", battery_pct=30.0)
    output = tmp_path / "ups.dev"
    exporter = VirtualUpsExporter(virtual_ups_path=output, recharge_start=start)
    snapshot = _snapshot()
    calculation = calculate_safety(
        inputs=SafetyInputs(13.3, 20.0, BlackoutKind.ONLINE, 5), snapshot=snapshot
    )
    charged = replace(
        start, wall_time_utc=start.wall_time_utc + timedelta(minutes=12), battery_pct=34.0
    )
    exporter.publish(PollPublicationContext(charged, snapshot, calculation, 1.0))
    before = output.read_text()
    assert "battery.recharge.runtime: 11880\n" in before
    exporter.note_recharge_boundary()
    assert output.read_text() == before
    exporter.publish(PollPublicationContext(charged, snapshot, calculation, 1.0))
    assert "battery.recharge.runtime: 0\n" in output.read_text()
    growth = replace(
        charged, wall_time_utc=charged.wall_time_utc + timedelta(minutes=2), battery_pct=36.0
    )
    exporter.publish(PollPublicationContext(growth, snapshot, calculation, 1.0))
    assert "battery.recharge.runtime: 3840\n" in output.read_text()


@pytest.mark.parametrize(("failure_age", "expected_eta"), [(1.0, "11880"), (30.0, "0")])
def test_recharge_eta_retains_only_unexpired_cycle(
    tmp_path: Path,
    failure_age: float,
    expected_eta: str,
) -> None:
    now = [0.0]
    started = _observation("OL CHRG", battery_pct=30.0)
    output = tmp_path / "ups.dev"
    exporter = VirtualUpsExporter(
        virtual_ups_path=output,
        max_publication_age_s=2.0,
        monotonic_clock=lambda: now[0],
        recharge_start=started,
    )
    snapshot = _snapshot()
    calculation = calculate_safety(
        inputs=SafetyInputs(13.3, 20.0, BlackoutKind.ONLINE, 5), snapshot=snapshot
    )
    exporter.publish(PollPublicationContext(started, snapshot, calculation, 1.0))
    now[0] = failure_age
    exporter.handle_poll_failure(ConnectionError("down"))
    recovered = replace(
        _observation("OL CHRG", battery_pct=34.0),
        wall_time_utc=started.wall_time_utc + timedelta(minutes=12),
    )
    exporter.publish(PollPublicationContext(recovered, snapshot, calculation, 1.0))
    assert f"battery.recharge.runtime: {expected_eta}\n" in output.read_text()


def _publish_online(exporter: VirtualUpsExporter) -> None:
    observation = _observation(battery_pct=73.0)
    snapshot = _snapshot()
    calculation = calculate_safety(
        inputs=SafetyInputs(13.3, 20.0, BlackoutKind.ONLINE, 5),
        snapshot=snapshot,
    )
    exporter.publish(PollPublicationContext(observation, snapshot, calculation, 1.0))


def test_publication_returns_exact_result_derived_from_single_poll(tmp_path: Path) -> None:
    output = tmp_path / "ups.dev"
    exporter = VirtualUpsExporter(virtual_ups_path=output)
    observation = _observation("OB LB")
    snapshot = _snapshot()
    calculation = calculate_safety(
        inputs=SafetyInputs(13.3, 20.0, BlackoutKind.BLACKOUT_REAL, 5), snapshot=snapshot
    )
    result = exporter.publish(PollPublicationContext(observation, snapshot, calculation, 1.0))
    text = output.read_text()
    assert f"ups.status: {result.virtual_status_token}\n" in text
    assert f"ups.raw.status: {result.raw_status}\n" in text
    assert result.raw_lb_observed
    assert "ups.raw.lb_observed: yes\n" in text
    assert f"ups.safety.event_class: {result.event_class.value}\n" in text


def test_contradictory_charging_flags_keep_runtime(tmp_path: Path) -> None:
    metrics, _ = _publish_metrics(
        tmp_path, status="OL CHRG DISCHRG", blackout_kind=BlackoutKind.ONLINE, battery_pct=73.0
    )
    assert metrics["battery.runtime"]


def test_rtc_recovery_accepts_fresh_exporter_output(tmp_path: Path, monkeypatch) -> None:
    marker = tmp_path / "rtc-attempted"
    marker.write_text("00000000-0000-0000-0000-000000000001")
    output = tmp_path / "ups.dev"
    _publish_online(VirtualUpsExporter(virtual_ups_path=output))
    monkeypatch.setattr(rtc.subprocess, "run", lambda *a, **kw: SimpleNamespace(stdout="OL\n"))
    rtc.recover(tmp_path, output, output.stat().st_mtime, "00000000-0000-0000-0000-000000000002")
    assert not marker.exists()


def _publish_metrics(
    tmp_path: Path,
    *,
    status: str,
    blackout_kind: BlackoutKind,
    battery_pct: float,
) -> tuple[dict[str, str], SafetyCalculation]:
    output = tmp_path / "ups.dev"
    exporter = VirtualUpsExporter(virtual_ups_path=output)
    observation = _observation(status, battery_pct=battery_pct)
    snapshot = _snapshot()
    calculation = calculate_safety(
        inputs=SafetyInputs(13.3, 20.0, blackout_kind, 5),
        snapshot=snapshot,
    )
    exporter.publish(PollPublicationContext(observation, snapshot, calculation, 1.0))
    metrics = dict(
        line.split(": ", maxsplit=1) for line in output.read_text(encoding="utf-8").splitlines()
    )
    return metrics, calculation


def test_recharging_online_publication_uses_physical_charge_without_runtime(
    tmp_path: Path,
) -> None:
    metrics, _ = _publish_metrics(
        tmp_path,
        status="OL CHRG",
        blackout_kind=BlackoutKind.ONLINE,
        battery_pct=73.0,
    )

    assert metrics["battery.charge"] == "73"
    assert metrics["battery.runtime"] == ""


def test_online_publication_reports_physical_charge(tmp_path: Path) -> None:
    metrics, calculation = _publish_metrics(
        tmp_path,
        status="OL",
        blackout_kind=BlackoutKind.ONLINE,
        battery_pct=73.0,
    )

    assert metrics["battery.charge"] == "73"
    assert metrics["battery.recharge.runtime"] == "0"
    assert int(metrics["battery.runtime"]) == round(calculation.runtime_minutes * 60.0)


def test_outage_publication_keeps_modeled_charge_and_runtime(tmp_path: Path) -> None:
    metrics, calculation = _publish_metrics(
        tmp_path,
        status="OB DISCHRG",
        blackout_kind=BlackoutKind.BLACKOUT_REAL,
        battery_pct=73.0,
    )

    assert metrics["battery.charge"] == str(calculation.charge_percent)
    assert metrics["battery.charge"] != "73"
    assert int(metrics["battery.runtime"]) == round(calculation.runtime_minutes * 60.0)


@pytest.mark.parametrize("status", ["OL OB CHRG", "OL CAL CHRG"])
def test_conflicting_online_status_does_not_override_outage_metrics(
    tmp_path: Path,
    status: str,
) -> None:
    metrics, calculation = _publish_metrics(
        tmp_path,
        status=status,
        blackout_kind=BlackoutKind.BLACKOUT_REAL,
        battery_pct=73.0,
    )

    assert metrics["battery.charge"] == str(calculation.charge_percent)
    assert int(metrics["battery.runtime"]) == round(calculation.runtime_minutes * 60.0)
    assert metrics["battery.recharge.runtime"] == "0"


def test_poll_loss_uses_grace_then_explicit_lb_fail_safe(tmp_path: Path) -> None:
    now = [0.0]
    exporter = VirtualUpsExporter(
        virtual_ups_path=tmp_path / "ups.dev",
        max_publication_age_s=2.0,
        monotonic_clock=lambda: now[0],
    )
    _publish_online(exporter)

    now[0] = 1.0
    temporary = exporter.handle_poll_failure(ConnectionError("NUT down"))
    assert temporary.state == PublicationFreshnessState.TEMPORARILY_UNAVAILABLE
    assert "ups.status: OL" in (tmp_path / "ups.dev").read_text()

    now[0] = 29.99
    assert not exporter.handle_poll_failure(ConnectionError("still down")).fail_safe_active
    now[0] = 30.0
    stale = exporter.handle_poll_failure(ConnectionError("NUT still down"))
    assert stale.state == PublicationFreshnessState.STALE_FAILED
    assert stale.fail_safe_active
    assert "ups.status: OB DISCHRG LB" in (tmp_path / "ups.dev").read_text()
    assert "ups.safety.freshness: stale_failed" in (tmp_path / "ups.dev").read_text()
    assert "ups.safety.lb_source: telemetry_loss" in (tmp_path / "ups.dev").read_text()
    assert "ups.raw.status: none\n" in (tmp_path / "ups.dev").read_text()
    assert not exporter.watchdog_healthy


def test_outage_loss_uses_remaining_margin_and_logs_once(tmp_path: Path, caplog) -> None:
    now = [0.0]
    output = tmp_path / "ups.dev"
    exporter = VirtualUpsExporter(
        virtual_ups_path=output, max_publication_age_s=30.0, monotonic_clock=lambda: now[0]
    )
    observation = _observation("OB DISCHRG")
    snapshot = _snapshot()
    calculation = calculate_safety(
        inputs=SafetyInputs(13.3, 20.0, BlackoutKind.BLACKOUT_REAL, 5), snapshot=snapshot
    )
    calculation = replace(calculation, runtime_minutes=5.1)
    exporter.publish(PollPublicationContext(observation, snapshot, calculation, 1.0))

    now[0] = 1.0
    assert not exporter.handle_poll_failure(ConnectionError("down")).fail_safe_active
    now[0] = 29.99
    assert not exporter.handle_poll_failure(ConnectionError("still down")).fail_safe_active
    now[0] = 30.0
    assert exporter.handle_poll_failure(ConnectionError("down")).fail_safe_active
    exporter.handle_poll_failure(ConnectionError("still down"))
    assert "ups.safety.lb_source: telemetry_loss" in output.read_text()
    assert (
        sum(
            getattr(record, "event_type", None) == "safety_telemetry_loss_lb"
            for record in caplog.records
        )
        == 1
    )


def test_outage_loss_preserves_existing_modeled_lb(tmp_path: Path) -> None:
    now = [0.0]
    output = tmp_path / "ups.dev"
    exporter = VirtualUpsExporter(
        virtual_ups_path=output, max_publication_age_s=2.0, monotonic_clock=lambda: now[0]
    )
    observation = _observation("OB DISCHRG")
    snapshot = _snapshot()
    calculation = calculate_safety(
        inputs=SafetyInputs(10.8, 20.0, BlackoutKind.BLACKOUT_REAL, 5), snapshot=snapshot
    )
    exporter.publish(PollPublicationContext(observation, snapshot, calculation, 1.0))
    original = output.read_text()
    assert " LB" in original

    now[0] = 0.0
    exporter.handle_poll_failure(ConnectionError("down"))
    assert output.read_text() == original
    now[0] = 31.0
    exporter.handle_poll_failure(ConnectionError("still down"))
    assert output.read_text() == original


@pytest.mark.parametrize(
    ("status", "kind", "percent", "timing"),
    [
        ("OL", BlackoutKind.ONLINE, 100.0, (44.0, 180.0)),
        ("OL", BlackoutKind.ONLINE, 100.0, (9.0, 60.0)),
        ("OB DISCHRG", BlackoutKind.BLACKOUT_REAL, 80.0, (5.0, 30.0)),
        ("OB DISCHRG", BlackoutKind.BLACKOUT_REAL, 80.0, (5 + 10 / 60, 30.0)),
        ("OB DISCHRG", BlackoutKind.BLACKOUT_REAL, None, (5 + 10 / 60, 30.0)),
        ("OB CAL", BlackoutKind.BLACKOUT_TEST, 80.0, (2 + 10 / 60, 30.0)),
        ("OL", BlackoutKind.ONLINE, 95.0, (44.0, 30.0)),
        ("OL CHRG", BlackoutKind.ONLINE, 100.0, (44.0, 30.0)),
        ("OL", BlackoutKind.ONLINE, None, (44.0, 30.0)),
        ("OL OB", BlackoutKind.BLACKOUT_REAL, 100.0, (44.0, 30.0)),
        ("OB CAL", BlackoutKind.BLACKOUT_TEST, 100.0, (44.0, 30.0)),
        ("UNKNOWN", BlackoutKind.UNKNOWN, 100.0, (44.0, 30.0)),
    ],
)
def test_loss_deadline_uses_eligible_last_reserve(
    tmp_path: Path,
    status: str,
    kind: BlackoutKind,
    percent: float | None,
    timing: tuple[float, float],
) -> None:
    runtime, deadline = timing
    now = [0.0]
    exporter = VirtualUpsExporter(
        virtual_ups_path=tmp_path / "ups.dev", monotonic_clock=lambda: now[0]
    )
    observation = _observation(status, battery_pct=percent)
    snapshot = _snapshot()
    calculation = calculate_safety(inputs=SafetyInputs(13.3, 20.0, kind, 5), snapshot=snapshot)
    calculation = replace(calculation, runtime_minutes=runtime)
    exporter.publish(PollPublicationContext(observation, snapshot, calculation, 1.0))
    now[0] = deadline - 0.01
    assert not exporter.handle_poll_failure(ConnectionError("down")).fail_safe_active
    now[0] = deadline
    assert exporter.handle_poll_failure(ConnectionError("still down")).fail_safe_active


def test_invalid_observation_shortens_extended_deadline_without_reset(tmp_path: Path) -> None:
    now = [0.0]
    exporter = VirtualUpsExporter(
        virtual_ups_path=tmp_path / "ups.dev", monotonic_clock=lambda: now[0]
    )
    observation = _observation("OL", battery_pct=100.0)
    snapshot = _snapshot()
    calculation = calculate_safety(
        inputs=SafetyInputs(13.3, 20.0, BlackoutKind.ONLINE, 5), snapshot=snapshot
    )
    calculation = replace(calculation, runtime_minutes=44.0)
    exporter.publish(PollPublicationContext(observation, snapshot, calculation, 1.0))
    now[0] = 31.0
    assert exporter.handle_poll_failure(
        ConnectionError("invalid"), invalidate_reserve=True
    ).fail_safe_active


def test_custom_long_baseline_still_shortens_to_reserve_margin(tmp_path: Path) -> None:
    now = [0.0]
    exporter = VirtualUpsExporter(
        virtual_ups_path=tmp_path / "ups.dev",
        max_publication_age_s=120.0,
        monotonic_clock=lambda: now[0],
    )
    observation = _observation("OB DISCHRG", battery_pct=None)
    snapshot = _snapshot()
    calculation = calculate_safety(
        inputs=SafetyInputs(13.3, 20.0, BlackoutKind.BLACKOUT_REAL, 5), snapshot=snapshot
    )
    calculation = replace(calculation, runtime_minutes=6.0)
    exporter.publish(PollPublicationContext(observation, snapshot, calculation, 1.0))
    now[0] = 59.99
    assert not exporter.handle_poll_failure(ConnectionError("down")).fail_safe_active
    now[0] = 60.0
    assert exporter.handle_poll_failure(ConnectionError("still down")).fail_safe_active


@pytest.mark.parametrize(
    ("transport_budget_s", "expected_grace_s"),
    ((29.999, 30.0), (30.0, 30.0), (30.001, 30.001)),
)
def test_telemetry_loss_grace_has_exact_transport_floor_boundary(
    transport_budget_s: float,
    expected_grace_s: float,
) -> None:
    nut_timeout_s = (transport_budget_s - 2.0) / 5.0

    assert telemetry_loss_grace_s(
        shutdown_minutes=5,
        nut_timeout_s=nut_timeout_s,
        polling_interval_s=1.0,
    ) == pytest.approx(expected_grace_s)


@pytest.mark.parametrize(
    ("shutdown_minutes", "nut_timeout_s", "polling_interval_s", "error_fragment"),
    (
        (True, 2.0, 1.0, "shutdown"),
        (5, float("nan"), 1.0, "nut_timeout"),
        (5, 2.0, 0.0, "polling_interval"),
    ),
)
def test_telemetry_loss_grace_rejects_unsafe_inputs(
    shutdown_minutes: int,
    nut_timeout_s: float,
    polling_interval_s: float,
    error_fragment: str,
) -> None:
    with pytest.raises(ValueError, match=error_fragment):
        telemetry_loss_grace_s(
            shutdown_minutes=shutdown_minutes,
            nut_timeout_s=nut_timeout_s,
            polling_interval_s=polling_interval_s,
        )


def test_steady_state_loss_keeps_last_output_until_derived_deadline(
    tmp_path: Path,
) -> None:
    now = [0.0]
    exporter = VirtualUpsExporter(
        virtual_ups_path=tmp_path / "ups.dev",
        max_publication_age_s=30.0,
        monotonic_clock=lambda: now[0],
    )
    _publish_online(exporter)

    now[0] = 29.999
    temporary = exporter.handle_poll_failure(ConnectionError("NUT restart"))
    assert temporary.state == PublicationFreshnessState.TEMPORARILY_UNAVAILABLE
    assert "ups.status: OL" in (tmp_path / "ups.dev").read_text()

    now[0] = 30.001
    stale = exporter.handle_poll_failure(ConnectionError("NUT remains down"))
    assert stale.state == PublicationFreshnessState.STALE_FAILED
    assert stale.fail_safe_active
    assert "ups.status: OB DISCHRG LB" in (tmp_path / "ups.dev").read_text()


def test_steady_state_recovery_before_derived_deadline_restores_fresh(
    tmp_path: Path,
) -> None:
    now = [0.0]
    exporter = VirtualUpsExporter(
        virtual_ups_path=tmp_path / "ups.dev",
        max_publication_age_s=30.0,
        monotonic_clock=lambda: now[0],
    )
    _publish_online(exporter)

    now[0] = 29.999
    temporary = exporter.handle_poll_failure(ConnectionError("NUT restart"))
    assert temporary.state == PublicationFreshnessState.TEMPORARILY_UNAVAILABLE
    _publish_online(exporter)

    freshness = exporter.freshness(now=now[0])
    assert freshness.state == PublicationFreshnessState.FRESH
    assert not freshness.fail_safe_active


def test_watchdog_survives_telemetry_loss_only_within_current_publication_grace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]
    output = tmp_path / "ups.dev"
    exporter = VirtualUpsExporter(
        virtual_ups_path=output, max_publication_age_s=180.0, monotonic_clock=lambda: now[0]
    )
    exporter.handle_poll_failure(ConnectionError("cold start"))
    assert not exporter.watchdog_healthy

    _publish_online(exporter)
    assert exporter.watchdog_healthy
    for age in (36.0, 120.0, 179.0):
        now[0] = age
        assert exporter.handle_poll_failure(ConnectionError("NUT down")).state == (
            PublicationFreshnessState.TEMPORARILY_UNAVAILABLE
        )
        assert exporter.watchdog_healthy

    now[0] = 180.0
    assert exporter.handle_poll_failure(ConnectionError("NUT down")).fail_safe_active
    assert "ups.status: OB DISCHRG LB" in output.read_text()
    assert not exporter.watchdog_healthy

    _publish_online(exporter)
    assert exporter.watchdog_healthy

    def fail_write(*_args, **_kwargs):
        raise OSError("EIO")

    monkeypatch.setattr("src.virtual_ups_exporter._atomic_write_text", fail_write)
    with pytest.raises(SafetyPublicationError):
        _publish_online(exporter)
    assert not exporter.watchdog_healthy


def test_watchdog_rejects_previous_process_output_and_expired_current_output(
    tmp_path: Path,
) -> None:
    now = [0.0]
    output = tmp_path / "ups.dev"
    output.write_text("ups.status: OL\n")
    exporter = VirtualUpsExporter(
        virtual_ups_path=output, max_publication_age_s=180.0, monotonic_clock=lambda: now[0]
    )
    exporter.handle_poll_failure(ConnectionError("cold start"))
    assert not exporter.watchdog_healthy

    _publish_online(exporter)
    now[0] = 180.0
    assert not exporter.watchdog_healthy
    assert exporter.handle_poll_failure(ConnectionError("NUT down")).fail_safe_active


def test_freshness_tracker_cold_start_expires_without_physical_publication() -> None:
    tracker = PublicationFreshnessTracker(
        initial_monotonic=10.0,
        initial_file_age_s=None,
        max_age_s=30.0,
    )

    waiting = tracker.evaluate(39.999, last_error=None, has_current_publication=False)
    assert waiting.state == PublicationFreshnessState.TEMPORARILY_UNAVAILABLE
    assert waiting.reason == "no_physical_publication"

    expired = tracker.evaluate(40.0, last_error=None, has_current_publication=False)
    assert expired.state == PublicationFreshnessState.STALE_FAILED
    assert expired.reason == "no_physical_publication_before_cold_start_deadline"
    assert tracker.state == PublicationFreshnessState.TEMPORARILY_UNAVAILABLE


def test_freshness_tracker_tracks_previous_file_and_current_recovery() -> None:
    tracker = PublicationFreshnessTracker(
        initial_monotonic=10.0,
        initial_file_age_s=2.0,
        max_age_s=30.0,
    )

    current = tracker.evaluate(10.0, last_error="NUT down", has_current_publication=False)
    assert current.state == PublicationFreshnessState.TEMPORARILY_UNAVAILABLE
    assert current.age_s == pytest.approx(2.0)
    assert current.reason == "NUT down"

    tracker.record_success(12.0)
    fresh = tracker.evaluate(12.0, last_error=None, has_current_publication=True)
    assert fresh.state == PublicationFreshnessState.FRESH
    assert fresh.age_s == 0.0

    stale = tracker.evaluate(42.1, last_error=None, has_current_publication=True)
    assert stale.state == PublicationFreshnessState.STALE_FAILED
    assert stale.reason == "publication_age_exceeded"


def test_freshness_tracker_rejects_nonfinite_clock() -> None:
    tracker = PublicationFreshnessTracker(
        initial_monotonic=0.0,
        initial_file_age_s=None,
        max_age_s=30.0,
    )

    with pytest.raises(ValueError, match="clock must be finite"):
        tracker.evaluate(float("nan"), last_error=None, has_current_publication=False)


def test_no_file_cold_start_repeated_loss_stays_unavailable_without_synthetic_lb(
    tmp_path: Path,
) -> None:
    now = [0.0]
    output = tmp_path / "ups.dev"
    exporter = VirtualUpsExporter(
        virtual_ups_path=output,
        max_publication_age_s=2.0,
        monotonic_clock=lambda: now[0],
    )

    temporary = exporter.handle_poll_failure(ConnectionError("NUT unavailable"))
    assert temporary.state == PublicationFreshnessState.TEMPORARILY_UNAVAILABLE
    assert temporary.reason == "ConnectionError: NUT unavailable"
    assert not output.exists()
    assert not exporter.watchdog_healthy

    now[0] = 29.99
    assert exporter.handle_poll_failure(ConnectionError("down")).state == (
        PublicationFreshnessState.TEMPORARILY_UNAVAILABLE
    )
    now[0] = 30.0
    stale = exporter.handle_poll_failure(ConnectionError("NUT still unavailable"))
    assert stale.state == PublicationFreshnessState.STALE_FAILED
    assert not stale.fail_safe_active

    now[0] = 30.0
    repeated = exporter.handle_poll_failure(ConnectionError("NUT remains unavailable"))
    assert repeated.state == PublicationFreshnessState.STALE_FAILED
    assert not repeated.fail_safe_active
    assert not output.exists()
    assert not exporter.watchdog_healthy


def test_stale_previous_output_is_replaced_by_explicit_fail_safe(tmp_path: Path) -> None:
    output = tmp_path / "ups.dev"
    output.write_text("ups.status: OL\n", encoding="utf-8")
    old = time.time() - 30.0
    os.utime(output, (old, old))
    exporter = VirtualUpsExporter(
        virtual_ups_path=output,
        max_publication_age_s=2.0,
        monotonic_clock=lambda: 0.0,
    )

    stale = exporter.handle_poll_failure(ConnectionError("NUT unavailable"))
    assert stale.state == PublicationFreshnessState.STALE_FAILED
    assert stale.fail_safe_active
    contents = output.read_text(encoding="utf-8")
    assert "ups.status: OB DISCHRG LB" in contents
    assert "ups.status: OL" not in contents


def test_fresh_recovery_clears_only_publication_failure(tmp_path: Path) -> None:
    now = [0.0]
    exporter = VirtualUpsExporter(
        virtual_ups_path=tmp_path / "ups.dev",
        max_publication_age_s=1.0,
        monotonic_clock=lambda: now[0],
    )
    _publish_online(exporter)
    now[0] = 30.0
    exporter.handle_poll_failure(ConnectionError("NUT down"))

    _publish_online(exporter)

    freshness = exporter.freshness(now=now[0])
    assert freshness.state == PublicationFreshnessState.FRESH
    assert not freshness.fail_safe_active
    assert exporter.watchdog_healthy
    assert "ups.status: OL" in (tmp_path / "ups.dev").read_text()
    assert "ups.safety.freshness: fresh" in (tmp_path / "ups.dev").read_text()
    assert "ups.safety.failure_reason: none\n" in (tmp_path / "ups.dev").read_text()


def test_failed_fail_safe_invalidates_old_output(tmp_path: Path, monkeypatch) -> None:
    now = [0.0]
    exporter = VirtualUpsExporter(
        virtual_ups_path=tmp_path / "ups.dev",
        max_publication_age_s=1.0,
        monotonic_clock=lambda: now[0],
    )
    _publish_online(exporter)
    now[0] = 30.0

    def fail_write(*_args, **_kwargs):
        raise OSError("EIO")

    monkeypatch.setattr("src.virtual_ups_exporter._atomic_write_text", fail_write)
    with pytest.raises(SafetyPublicationError):
        exporter.handle_poll_failure(OSError("NUT unavailable"))
    assert not (tmp_path / "ups.dev").exists()
    assert not exporter.watchdog_healthy


def test_storage_diagnostics_progress_while_publication_is_blocked(
    tmp_path: Path, monkeypatch
) -> None:
    exporter = VirtualUpsExporter(virtual_ups_path=tmp_path / "ups.dev")
    entered = Event()
    updated = Event()
    original = _atomic_write_text

    def blocked_write(*args, **kwargs):
        entered.set()
        assert updated.wait(2)
        original(*args, **kwargs)

    def update_diagnostics():
        assert entered.wait(2)
        exporter.record_channel_error("storage", "queue overflow")
        exporter.record_channel_error("poll", "poll failure")
        exporter.clear_channel_error("poll")
        updated.set()

    monkeypatch.setattr("src.virtual_ups_exporter._atomic_write_text", blocked_write)
    worker = Thread(target=update_diagnostics)
    worker.start()
    try:
        _publish_online(exporter)
    finally:
        worker.join(3)
    assert not worker.is_alive()
    assert exporter.freshness().reason == "queue overflow"


def test_recharge_restore_progresses_while_publication_is_blocked(
    tmp_path: Path, monkeypatch
) -> None:
    output = tmp_path / "ups.dev"
    exporter = VirtualUpsExporter(virtual_ups_path=output)
    entered = Event()
    restored = Event()
    start = _observation("OL CHRG", battery_pct=30.0)
    last = replace(start, wall_time_utc=start.wall_time_utc + timedelta(seconds=9))
    live = replace(
        start, wall_time_utc=start.wall_time_utc + timedelta(seconds=10), battery_pct=34.0
    )
    snapshot = _snapshot()
    calculation = calculate_safety(
        inputs=SafetyInputs(13.3, 20.0, BlackoutKind.ONLINE, 5), snapshot=snapshot
    )
    original = _atomic_write_text

    def blocked_write(*args, **kwargs):
        entered.set()
        assert restored.wait(2)
        original(*args, **kwargs)

    def restore():
        assert entered.wait(2)
        exporter.restore_recharge_start(_sample(start), _sample(last))
        restored.set()

    monkeypatch.setattr("src.virtual_ups_exporter._atomic_write_text", blocked_write)
    worker = Thread(target=restore)
    worker.start()
    try:
        exporter.publish(PollPublicationContext(live, snapshot, calculation, 1.0))
    finally:
        worker.join(3)
    assert not worker.is_alive()
    next_live = replace(live, wall_time_utc=live.wall_time_utc + timedelta(seconds=1))
    exporter.publish(PollPublicationContext(next_live, snapshot, calculation, 1.0))
    assert "battery.recharge.runtime: 182\n" in output.read_text()


@pytest.mark.parametrize("expire_at", ["before_replace", "after_replace"])
def test_observation_expiring_during_write_is_fatal(
    tmp_path: Path, monkeypatch, expire_at: str
) -> None:
    now = [0.0]
    output = tmp_path / "ups.dev"
    exporter = VirtualUpsExporter(virtual_ups_path=output, monotonic_clock=lambda: now[0])
    observation = _observation(battery_pct=73.0)
    snapshot = _snapshot()
    calculation = calculate_safety(
        inputs=SafetyInputs(13.3, 20.0, BlackoutKind.ONLINE, 5), snapshot=snapshot
    )
    original = os.fdatasync if expire_at == "before_replace" else os.fsync

    def delayed_sync(fd):
        original(fd)
        now[0] = 30.0

    monkeypatch.setattr(os, "fdatasync" if expire_at == "before_replace" else "fsync", delayed_sync)
    with pytest.raises(SafetyPublicationError, match="observation expired"):
        exporter.publish(
            PollPublicationContext(
                observation, snapshot, calculation, 1.0, observed_at_monotonic=0.0
            )
        )
    assert not output.exists()
    assert not exporter.watchdog_healthy


def test_observation_time_controls_age_after_successful_write(tmp_path: Path) -> None:
    now = [10.0]
    exporter = VirtualUpsExporter(
        virtual_ups_path=tmp_path / "ups.dev", monotonic_clock=lambda: now[0]
    )
    observation = _observation(battery_pct=73.0)
    snapshot = _snapshot()
    calculation = calculate_safety(
        inputs=SafetyInputs(13.3, 20.0, BlackoutKind.ONLINE, 5), snapshot=snapshot
    )
    exporter.publish(
        PollPublicationContext(observation, snapshot, calculation, 1.0, observed_at_monotonic=0.0)
    )
    assert exporter.freshness().age_s == 10.0
    now[0] = 30.0
    assert exporter.freshness().state == PublicationFreshnessState.STALE_FAILED


@pytest.mark.parametrize("synthetic", [False, True])
def test_fatal_hook_runs_before_invalidation(tmp_path: Path, monkeypatch, synthetic: bool) -> None:
    now = [0.0]
    output = tmp_path / "ups.dev"
    calls = []
    exporter = VirtualUpsExporter(
        virtual_ups_path=output,
        monotonic_clock=lambda: now[0],
    )
    exporter.set_fatal_callback(lambda: calls.append(("fatal", output.exists())))
    _publish_online(exporter)
    now[0] = 30.0

    def fail_write(*_args, **_kwargs):
        raise OSError("EIO")

    monkeypatch.setattr("src.virtual_ups_exporter._atomic_write_text", fail_write)
    with pytest.raises(SafetyPublicationError):
        if synthetic:
            exporter.handle_poll_failure(OSError("NUT down"))
        else:
            _publish_online(exporter)
    assert calls == [("fatal", True)]
    assert not output.exists()


def test_default_publication_and_invalidation_deadlines(tmp_path: Path, monkeypatch) -> None:
    deadlines = []

    def run(operation, *, deadline_s, operation_name):
        deadlines.append((operation_name, deadline_s))
        return operation()

    monkeypatch.setattr("src.virtual_ups_exporter._run_with_deadline", run)
    exporter = VirtualUpsExporter(virtual_ups_path=tmp_path / "ups.dev")
    _publish_online(exporter)
    exporter.invalidate_output()
    assert deadlines == [("publication write", 60.0), ("publication invalidation", 10.0)]


def test_blocked_publication_is_detected_by_deadline(tmp_path: Path, monkeypatch) -> None:
    exporter = VirtualUpsExporter(
        virtual_ups_path=tmp_path / "ups.dev",
        publication_deadline_s=0.02,
    )

    def blocked_write(*_args, **_kwargs):
        time.sleep(1.0)

    monkeypatch.setattr("src.virtual_ups_exporter._atomic_write_text", blocked_write)
    with pytest.raises(SafetyPublicationError, match="deadline"):
        _publish_online(exporter)
    assert not (tmp_path / "ups.dev").exists()


def test_alarm_during_atomic_cleanup_leaves_no_owned_temp(tmp_path: Path, monkeypatch) -> None:
    temporary = tmp_path / ".ups.dev.injected.tmp"
    temporary.write_bytes(b"payload\n")
    info = temporary.stat()
    identity = (info.st_dev, info.st_ino)
    original_unlink = Path.unlink
    injected = False

    def alarm_on_owned_temp(path: Path, *, missing_ok: bool = False) -> None:
        nonlocal injected
        if path == temporary and not injected:
            injected = True
            signal.raise_signal(signal.SIGALRM)
        original_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", alarm_on_owned_temp)
    with pytest.raises(TimeoutError, match="publication write.*deadline"):
        _run_with_deadline(
            lambda: cleanup_atomic_publication(temporary, None, identity, None),
            deadline_s=0.2,
            operation_name="publication write cleanup",
        )

    assert injected
    assert not temporary.exists()


def test_alarm_during_cleanup_preserves_primary_write_failure(tmp_path: Path, monkeypatch) -> None:
    output = tmp_path / "ups.dev"
    original_unlink = Path.unlink

    def alarm_on_owned_temp(path: Path, *, missing_ok: bool = False) -> None:
        if path.parent == tmp_path and path.name.startswith(f".{output.name}."):
            signal.raise_signal(signal.SIGALRM)
        original_unlink(path, missing_ok=missing_ok)

    def fail_sync(_descriptor: int) -> None:
        raise OSError("EIO during publication sync")

    monkeypatch.setattr(Path, "unlink", alarm_on_owned_temp)
    monkeypatch.setattr("src.virtual_ups_exporter.os.fdatasync", fail_sync)
    with pytest.raises(OSError, match="EIO during publication sync"):
        _atomic_write_text(output, "payload\n", mode=0o644, byte_limit=1024)

    assert not output.exists()
    assert not tuple(tmp_path.glob(f".{output.name}.*.tmp"))


def test_atomic_publication_keeps_temporary_private_until_replace(
    tmp_path: Path,
    monkeypatch,
) -> None:
    output = tmp_path / "ups.dev"
    create_modes: list[int] = []
    real_open = os.open

    def tracking_open(*args, **kwargs) -> int:
        if len(args) >= 3:
            create_modes.append(args[2])
        return real_open(*args, **kwargs)

    monkeypatch.setattr("src.virtual_ups_exporter.os.open", tracking_open)

    _atomic_write_text(output, "payload\n", mode=0o644, byte_limit=1024)

    assert create_modes == [0o600]
    assert output.stat().st_mode & 0o777 == 0o644


def test_fstat_failure_closes_fd_and_removes_owned_temp(
    tmp_path: Path,
    monkeypatch,
) -> None:
    output = tmp_path / "ups.dev"
    output.write_text("original\n", encoding="utf-8")
    unrelated = tmp_path / ".unrelated.tmp"
    unrelated.write_bytes(b"keep\n")
    opened: list[tuple[Path, int]] = []
    closed: list[int] = []
    fstat_calls: list[int] = []
    lstat_paths: list[Path] = []
    real_open = os.open
    real_close = os.close
    real_lstat = os.lstat
    real_fstat = os.fstat

    def tracking_open(*args, **kwargs) -> int:
        descriptor = real_open(*args, **kwargs)
        opened.append((Path(args[0]), descriptor))
        return descriptor

    def tracking_close(descriptor: int) -> None:
        closed.append(descriptor)
        real_close(descriptor)

    def failing_fstat(descriptor: int):
        if opened and descriptor == opened[0][1] and descriptor not in closed:
            fstat_calls.append(descriptor)
            raise OSError("injected temporary fstat failure")
        return real_fstat(descriptor)

    def tracking_lstat(path: str | Path, *args, **kwargs):
        lstat_paths.append(Path(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr("src.virtual_ups_exporter.os.open", tracking_open)
    monkeypatch.setattr("src.virtual_ups_exporter.os.close", tracking_close)
    monkeypatch.setattr("src.virtual_ups_exporter.os.lstat", tracking_lstat)
    monkeypatch.setattr("src.virtual_ups_exporter.os.fstat", failing_fstat)

    with pytest.raises(OSError, match="injected temporary fstat failure"):
        _atomic_write_text(output, "replacement\n", mode=0o644, byte_limit=1024)

    assert len(opened) == 1
    temporary, descriptor = opened[0]
    assert fstat_calls == [descriptor]
    assert temporary in lstat_paths
    assert closed == [descriptor]
    assert not temporary.exists()
    assert output.read_text(encoding="utf-8") == "original\n"
    assert unrelated.read_bytes() == b"keep\n"


def test_first_lstat_failure_closes_fd_and_removes_owned_temp(
    tmp_path: Path,
    monkeypatch,
) -> None:
    output = tmp_path / "ups.dev"
    output.write_text("original\n", encoding="utf-8")
    opened: list[tuple[Path, int]] = []
    closed: list[int] = []
    lstat_calls: list[Path] = []
    failed = False
    primary_error = OSError("injected temporary lstat failure")
    real_open = os.open
    real_close = os.close
    real_lstat = os.lstat

    def tracking_open(*args, **kwargs) -> int:
        descriptor = real_open(*args, **kwargs)
        opened.append((Path(args[0]), descriptor))
        return descriptor

    def tracking_close(descriptor: int) -> None:
        closed.append(descriptor)
        real_close(descriptor)

    def failing_first_lstat(path: str | Path, *args, **kwargs):
        nonlocal failed
        path_obj = Path(path)
        lstat_calls.append(path_obj)
        if (
            not args
            and not kwargs
            and path_obj.parent == tmp_path
            and path_obj.name.startswith(f".{output.name}.")
            and not failed
        ):
            failed = True
            raise primary_error
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr("src.virtual_ups_exporter.os.open", tracking_open)
    monkeypatch.setattr("src.virtual_ups_exporter.os.close", tracking_close)
    monkeypatch.setattr("src.virtual_ups_exporter.os.lstat", failing_first_lstat)

    with pytest.raises(OSError) as raised:
        _atomic_write_text(output, "replacement\n", mode=0o644, byte_limit=1024)

    assert raised.value is primary_error
    assert len(opened) == 1
    temporary, descriptor = opened[0]
    assert temporary in lstat_calls
    assert closed == [descriptor]
    assert output.read_text(encoding="utf-8") == "original\n"
    assert not temporary.exists()
    assert not tuple(tmp_path.glob(f".{output.name}.*.tmp"))


def test_both_identity_inspections_fail_and_leave_temp_unlinked(
    tmp_path: Path,
    monkeypatch,
) -> None:
    output = tmp_path / "ups.dev"
    output.write_text("original\n", encoding="utf-8")
    unrelated = tmp_path / ".unrelated.tmp"
    unrelated.write_bytes(b"keep\n")
    opened: list[tuple[Path, int]] = []
    closed: list[int] = []
    real_open = os.open
    real_close = os.close
    real_lstat = os.lstat
    real_fstat = os.fstat

    def tracking_open(*args, **kwargs) -> int:
        descriptor = real_open(*args, **kwargs)
        opened.append((Path(args[0]), descriptor))
        return descriptor

    def tracking_close(descriptor: int) -> None:
        closed.append(descriptor)
        real_close(descriptor)

    def failing_fstat(descriptor: int):
        if opened and descriptor == opened[0][1] and descriptor not in closed:
            raise OSError("injected temporary fstat failure")
        return real_fstat(descriptor)

    def failing_lstat(path: str | Path, *args, **kwargs):
        path_obj = Path(path)
        if (
            not args
            and not kwargs
            and path_obj.parent == tmp_path
            and path_obj.name.startswith(f".{output.name}.")
        ):
            raise OSError("injected temporary lstat failure")
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr("src.virtual_ups_exporter.os.open", tracking_open)
    monkeypatch.setattr("src.virtual_ups_exporter.os.close", tracking_close)
    monkeypatch.setattr("src.virtual_ups_exporter.os.fstat", failing_fstat)
    monkeypatch.setattr("src.virtual_ups_exporter.os.lstat", failing_lstat)

    with pytest.raises(OSError, match="injected temporary fstat failure"):
        _atomic_write_text(output, "replacement\n", mode=0o644, byte_limit=1024)

    assert len(opened) == 1
    temporary, descriptor = opened[0]
    assert closed == [descriptor]
    assert temporary.exists()
    assert output.read_text(encoding="utf-8") == "original\n"
    assert unrelated.read_bytes() == b"keep\n"


def test_mismatched_replaced_temp_is_not_unlinked(
    tmp_path: Path,
    monkeypatch,
) -> None:
    output = tmp_path / "ups.dev"
    output.write_text("original\n", encoding="utf-8")
    replacement = tmp_path / ".replacement.tmp"
    replacement.write_bytes(b"replacement must remain\n")
    opened: list[tuple[Path, int]] = []
    closed: list[int] = []
    real_open = os.open
    real_close = os.close
    real_lstat = os.lstat
    swapped = False

    def tracking_open(*args, **kwargs) -> int:
        descriptor = real_open(*args, **kwargs)
        opened.append((Path(args[0]), descriptor))
        return descriptor

    def tracking_close(descriptor: int) -> None:
        closed.append(descriptor)
        real_close(descriptor)

    def replace_before_lstat(path: str | Path, *args, **kwargs):
        nonlocal swapped
        path_obj = Path(path)
        if not args and not kwargs and opened and path_obj == opened[0][0] and not swapped:
            swapped = True
            os.replace(replacement, path)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr("src.virtual_ups_exporter.os.open", tracking_open)
    monkeypatch.setattr("src.virtual_ups_exporter.os.close", tracking_close)
    monkeypatch.setattr("src.virtual_ups_exporter.os.lstat", replace_before_lstat)

    with pytest.raises(OSError, match="temporary descriptor changed"):
        _atomic_write_text(output, "replacement\n", mode=0o644, byte_limit=1024)

    temporary, descriptor = opened[0]
    assert swapped
    assert closed == [descriptor]
    assert temporary.read_bytes() == b"replacement must remain\n"
    assert output.read_text(encoding="utf-8") == "original\n"


def test_nonregular_replaced_temp_is_not_unlinked(
    tmp_path: Path,
    monkeypatch,
) -> None:
    output = tmp_path / "ups.dev"
    output.write_text("original\n", encoding="utf-8")
    unrelated = tmp_path / ".unrelated.tmp"
    unrelated.write_bytes(b"keep\n")
    opened: list[tuple[Path, int]] = []
    closed: list[int] = []
    real_open = os.open
    real_close = os.close
    real_lstat = os.lstat
    swapped = False

    def tracking_open(*args, **kwargs) -> int:
        descriptor = real_open(*args, **kwargs)
        opened.append((Path(args[0]), descriptor))
        return descriptor

    def tracking_close(descriptor: int) -> None:
        closed.append(descriptor)
        real_close(descriptor)

    def replace_with_symlink(path: str | Path, *args, **kwargs):
        nonlocal swapped
        path_obj = Path(path)
        if not args and not kwargs and opened and path_obj == opened[0][0] and not swapped:
            swapped = True
            path_obj.unlink()
            path_obj.symlink_to(unrelated)
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr("src.virtual_ups_exporter.os.open", tracking_open)
    monkeypatch.setattr("src.virtual_ups_exporter.os.close", tracking_close)
    monkeypatch.setattr("src.virtual_ups_exporter.os.lstat", replace_with_symlink)

    with pytest.raises(OSError, match="temporary target is not a regular file"):
        _atomic_write_text(output, "replacement\n", mode=0o644, byte_limit=1024)

    temporary, descriptor = opened[0]
    assert swapped
    assert closed == [descriptor]
    assert temporary.is_symlink()
    assert temporary.read_bytes() == b"keep\n"
    assert unrelated.read_bytes() == b"keep\n"
    assert output.read_text(encoding="utf-8") == "original\n"


def test_worker_cleanup_restores_signal_mask_without_installing_handlers(
    tmp_path: Path,
    monkeypatch,
) -> None:
    temporary = tmp_path / ".ups.dev.worker.tmp"
    temporary.write_bytes(b"payload\n")
    info = temporary.lstat()
    identity = (info.st_dev, info.st_ino)
    forbidden_signal_calls: list[tuple[object, ...]] = []

    def forbidden_signal(*args) -> None:
        forbidden_signal_calls.append(args)
        raise AssertionError("worker cleanup must not call signal.signal")

    monkeypatch.setattr(
        "src.adapters.atomic_cleanup.signal.signal",
        forbidden_signal,
    )
    results: list[tuple[object, object]] = []

    def worker() -> None:
        desired = {signal.SIGUSR1}
        signal.pthread_sigmask(signal.SIG_SETMASK, desired)
        before = signal.pthread_sigmask(signal.SIG_BLOCK, set())
        signal.pthread_sigmask(signal.SIG_SETMASK, before)
        cleanup_atomic_publication(temporary, None, identity, None)
        after = signal.pthread_sigmask(signal.SIG_BLOCK, set())
        signal.pthread_sigmask(signal.SIG_SETMASK, after)
        results.append((before, after))

    thread = Thread(target=worker)
    thread.start()
    thread.join()

    assert results == [({signal.SIGUSR1}, {signal.SIGUSR1})]
    assert forbidden_signal_calls == []
    assert not temporary.exists()


@pytest.mark.parametrize("blocked_operation", ("unlink", "fsync"))
def test_blocked_output_invalidation_is_detected_by_deadline(
    tmp_path: Path,
    monkeypatch,
    blocked_operation: str,
) -> None:
    output = tmp_path / "ups.dev"
    output.write_text("ups.status: OL\n", encoding="utf-8")
    exporter = VirtualUpsExporter(
        virtual_ups_path=output,
        publication_deadline_s=0.02,
    )

    if blocked_operation == "unlink":
        original_unlink = Path.unlink

        def blocked_unlink(path: Path, *, missing_ok: bool = False) -> None:
            if path == output:
                time.sleep(1.0)
            original_unlink(path, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", blocked_unlink)
    else:
        original_fsync = os.fsync

        def blocked_fsync(file_descriptor: int) -> None:
            time.sleep(1.0)
            original_fsync(file_descriptor)

        monkeypatch.setattr("src.virtual_ups_exporter.os.fsync", blocked_fsync)

    started = time.monotonic()
    with pytest.raises(TimeoutError, match="publication invalidation.*deadline"):
        exporter.invalidate_output()

    assert time.monotonic() - started < 0.5
    # A timeout before unlink leaves the old file in place; it is still
    # untrusted because the caller's stop intent is independent of cleanup.
    assert output.exists() is (blocked_operation == "unlink")


def test_signal_after_operation_completion_does_not_fail_before_cancellation(
    monkeypatch,
) -> None:
    original_setitimer = signal.setitimer
    injected = False

    def setitimer(which: int, first: float, interval: float = 0.0) -> tuple[float, float]:
        nonlocal injected
        if first == 0.0 and not injected:
            injected = True
            os.kill(os.getpid(), signal.SIGALRM)
        return original_setitimer(which, first, interval)

    monkeypatch.setattr(signal, "setitimer", setitimer)
    _run_with_deadline(lambda: None, deadline_s=0.2, operation_name="completion-window")

    assert injected


def test_nested_deadline_does_not_extend_outer_alarm() -> None:
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)
    started = time.monotonic()

    def nested_operation() -> None:
        _run_with_deadline(
            lambda: time.sleep(0.03),
            deadline_s=0.2,
            operation_name="inner",
        )
        time.sleep(0.1)

    with pytest.raises(TimeoutError, match="outer"):
        _run_with_deadline(
            nested_operation,
            deadline_s=0.1,
            operation_name="outer",
        )

    assert time.monotonic() - started < 0.12
    restored_timer = signal.getitimer(signal.ITIMER_REAL)
    assert signal.getsignal(signal.SIGALRM) is previous_handler
    if previous_timer[0] > 0.0:
        assert restored_timer[0] < previous_timer[0]
        assert restored_timer[1] == pytest.approx(previous_timer[1])
    else:
        assert restored_timer == (0.0, 0.0)


def test_nested_blocked_operation_obeys_outer_deadline() -> None:
    started = time.monotonic()
    with pytest.raises(TimeoutError, match="outer"):
        _run_with_deadline(
            lambda: _run_with_deadline(
                lambda: time.sleep(0.4), deadline_s=0.3, operation_name="inner"
            ),
            deadline_s=0.05,
            operation_name="outer",
        )
    assert time.monotonic() - started < 0.2


def test_returning_earlier_alarm_preserves_inner_deadline() -> None:
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)
    seen = []
    try:
        signal.signal(signal.SIGALRM, lambda *_: seen.append(True))
        signal.setitimer(signal.ITIMER_REAL, 0.02)
        with pytest.raises(TimeoutError, match="inner"):
            _run_with_deadline(lambda: time.sleep(0.2), deadline_s=0.05, operation_name="inner")
        assert seen == [True]
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        signal.setitimer(signal.ITIMER_REAL, *previous_timer)


@pytest.mark.parametrize("ignored", [False, True])
def test_returning_earlier_alarm_is_not_delivered_twice(ignored: bool) -> None:
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)
    seen = []
    try:
        handler = signal.SIG_IGN if ignored else lambda *_: seen.append(True)
        signal.signal(signal.SIGALRM, handler)
        signal.setitimer(signal.ITIMER_REAL, 0.01)
        _run_with_deadline(lambda: time.sleep(0.04), deadline_s=0.2, operation_name="inner")
        assert seen == ([] if ignored else [True])
        assert signal.getitimer(signal.ITIMER_REAL) == (0.0, 0.0)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        signal.setitimer(signal.ITIMER_REAL, *previous_timer)


def test_periodic_earlier_alarm_remains_active_during_operation() -> None:
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)
    seen = []
    try:
        signal.signal(signal.SIGALRM, lambda *_: seen.append(True))
        signal.setitimer(signal.ITIMER_REAL, 0.01, 0.02)
        _run_with_deadline(lambda: time.sleep(0.065), deadline_s=0.2, operation_name="inner")
        assert len(seen) >= 3
        assert signal.getitimer(signal.ITIMER_REAL)[1] == pytest.approx(0.02)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        signal.setitimer(signal.ITIMER_REAL, *previous_timer)


def test_periodic_alarm_does_not_extend_nested_outer_deadline() -> None:
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)
    seen = []
    try:
        signal.signal(signal.SIGALRM, lambda *_: seen.append(True))
        signal.setitimer(signal.ITIMER_REAL, 0.02, 0.02)
        with pytest.raises(TimeoutError, match="outer"):
            _run_with_deadline(
                lambda: _run_with_deadline(
                    lambda: time.sleep(0.14), deadline_s=0.2, operation_name="inner"
                ),
                deadline_s=0.08,
                operation_name="outer",
            )
        assert len(seen) >= 2
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
        signal.setitimer(signal.ITIMER_REAL, *previous_timer)


def test_deadline_install_failure_does_not_leave_owner(monkeypatch) -> None:
    from src.adapters import deadline

    original = signal.signal
    with monkeypatch.context() as patch:
        patch.setattr(signal, "signal", lambda *_: (_ for _ in ()).throw(OSError("install")))
        with pytest.raises(OSError, match="install"):
            _run_with_deadline(lambda: None, deadline_s=0.2, operation_name="test")
    assert signal.signal is original
    assert deadline._owner is None
    _run_with_deadline(lambda: None, deadline_s=0.2, operation_name="test")


def test_deadline_cleanup_failure_does_not_mask_primary(monkeypatch) -> None:
    from src.adapters import deadline

    original_handler = signal.getsignal(signal.SIGALRM)
    original_timer = signal.getitimer(signal.ITIMER_REAL)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(deadline._AlarmOwner, "restore", lambda *_args, **_kw: 1 / 0)
            with pytest.raises(ValueError, match="primary") as failure:
                _run_with_deadline(
                    lambda: (_ for _ in ()).throw(ValueError("primary")),
                    deadline_s=0.2,
                    operation_name="test",
                )
        assert "Cannot restore publication alarm" in failure.value.__notes__[0]
        assert deadline._owner is None
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, original_handler)
        signal.setitimer(signal.ITIMER_REAL, *original_timer)


def test_deadline_cleanup_failure_is_not_hidden_by_caller_exception(monkeypatch) -> None:
    from src.adapters import deadline

    original_handler = signal.getsignal(signal.SIGALRM)
    original_timer = signal.getitimer(signal.ITIMER_REAL)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(deadline._AlarmOwner, "restore", lambda *_args, **_kw: 1 / 0)
            try:
                raise ValueError("unrelated")
            except ValueError:
                with pytest.raises(ZeroDivisionError):
                    _run_with_deadline(lambda: None, deadline_s=0.2, operation_name="test")
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, original_handler)
        signal.setitimer(signal.ITIMER_REAL, *original_timer)


def test_nested_deadline_restores_handler_after_inner_exception() -> None:
    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer = signal.getitimer(signal.ITIMER_REAL)

    def prior_handler(_signum: int, _frame: object) -> None:
        return None

    signal.signal(signal.SIGALRM, prior_handler)
    try:
        with pytest.raises(ValueError, match="inner failure"):
            _run_with_deadline(
                lambda: _run_with_deadline(
                    lambda: (_ for _ in ()).throw(ValueError("inner failure")),
                    deadline_s=0.1,
                    operation_name="inner",
                ),
                deadline_s=0.2,
                operation_name="outer",
            )
        assert signal.getsignal(signal.SIGALRM) is prior_handler
        restored_timer = signal.getitimer(signal.ITIMER_REAL)
        if previous_timer[0] > 0.0:
            assert restored_timer[0] < previous_timer[0]
            assert restored_timer[1] == pytest.approx(previous_timer[1])
        else:
            assert restored_timer == (0.0, 0.0)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0.0)
        signal.signal(signal.SIGALRM, previous_handler)


def test_non_main_safety_publication_fails_closed_without_unbounded_write(tmp_path: Path) -> None:
    exporter = VirtualUpsExporter(
        virtual_ups_path=tmp_path / "ups.dev",
    )
    observation = _observation()
    snapshot = _snapshot()
    calculation = calculate_safety(
        inputs=SafetyInputs(13.3, 20.0, BlackoutKind.ONLINE, 5),
        snapshot=snapshot,
    )
    failures: list[BaseException] = []

    def publish_from_worker() -> None:
        try:
            exporter.publish(PollPublicationContext(observation, snapshot, calculation, 1.0))
        except BaseException as error:
            failures.append(error)

    worker = Thread(target=publish_from_worker)
    worker.start()
    worker.join(timeout=8.0)

    assert not worker.is_alive()
    assert len(failures) == 1
    assert isinstance(failures[0], SafetyPublicationError)
    assert not (tmp_path / "ups.dev").exists()
