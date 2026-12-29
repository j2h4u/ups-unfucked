"""Generated real repository/command/publication scenarios, shortest cases first."""

import json
import time
from dataclasses import replace
from itertools import product
from threading import Event
from unittest.mock import Mock

import pytest

import src.adapters.nut_self_test as nut_self_test
import src.application.safety as safety
import src.monitor as monitor
from src.adapters.nut_telemetry import NutTelemetry
from src.adapters.telemetry_jsonl import TelemetryJsonlWriter
from src.domain.values import BlackoutKind
from src.self_test_dispatch import DispatchOutcome, DispatchPhase
from tests.monitor_steps import poll_once, run_poll_iteration
from tests.repository_wait import wait_idle
from tests.test_runtime_cutover import _daemon, _observation


def _restart(tmp_path, daemon, cal, next_cal):
    daemon.shutdown()
    later = (
        _observation("OL", 100, monotonic_ns=1_320_000_000_000, wall_offset_sec=120),
        _observation("OL", 100, monotonic_ns=1_440_000_000_000, wall_offset_sec=240),
    )
    daemon = _daemon(tmp_path, (cal, next_cal, *later))
    daemon.start()
    assert wait_idle(daemon._repository, 3)
    return daemon


def _assert_publications(daemon, first, second, expected):
    assert first.publication.event_class == expected
    assert second.publication.event_class == expected
    status = "OB DISCHRG" if expected == BlackoutKind.BLACKOUT_TEST else "OB DISCHRG LB"
    assert first.publication.virtual_status_token == status
    assert second.publication.virtual_status_token == status
    assert daemon._publisher.publications[-2:] == [first.publication, second.publication]


def _wait_for_dispatch_result(daemon):
    deadline = time.monotonic() + 3
    while daemon._self_test_dispatch.phase != DispatchPhase.RESULT:
        assert time.monotonic() < deadline
        time.sleep(0.001)
    assert wait_idle(daemon._repository, deadline - time.monotonic(), ready=False)


@pytest.mark.parametrize(
    "mode,acquired",
    tuple(product(("success", "stale", "unhealthy", "uncertain", "restart"), (1200.25, 1201.0))),
)
def test_repository_command_then_two_publications(tmp_path, monkeypatch, mode, acquired):
    entered, release = Event(), Event()
    monkeypatch.setattr(safety, "runtime_minutes", lambda *_args: 3.0)

    def credentials():
        entered.set()
        assert release.wait(3)
        return "user", "password"

    monkeypatch.setattr(nut_self_test, "read_credentials", credentials)
    command = Mock(
        side_effect=OSError("uncertain") if mode == "uncertain" else None,
        return_value=Mock(returncode=0),
    )
    monkeypatch.setattr(nut_self_test.subprocess, "run", command)
    online = _observation("OL", 100, monotonic_ns=1_200_000_000_000)
    cal = _observation("CAL", 90, monotonic_ns=int(acquired * 1e9))
    next_cal = _observation("CAL", 89, monotonic_ns=1_202_000_000_000)
    samples = (online, online, cal, next_cal) if mode == "stale" else (online, cal, next_cal)
    daemon = _daemon(tmp_path, samples)
    daemon._self_test_dispatch._monotonic = lambda: 1200.5
    daemon.start()
    daemon._first_valid_observation_monotonic_ns = 0
    try:
        assert wait_idle(daemon._repository, 3)
        poll_once(daemon)
        assert entered.wait(3)
        assert len(TelemetryJsonlWriter(tmp_path).self_test_attempts()) == 1
        if mode == "stale":
            poll_once(daemon)
        elif mode == "unhealthy":
            daemon._repository._fail("injected gap", permanent=True)
        release.set()
        _wait_for_dispatch_result(daemon)
        if mode == "uncertain":
            assert daemon._self_test_dispatch.outcome == DispatchOutcome.UNCERTAIN
        if mode == "restart":
            daemon = _restart(tmp_path, daemon, cal, next_cal)
        first = poll_once(daemon)
        second = poll_once(daemon)
        expected = (
            BlackoutKind.BLACKOUT_TEST
            if mode == "success" and acquired >= 1200.5
            else BlackoutKind.BLACKOUT_REAL
        )
        _assert_publications(daemon, first, second, expected)
        if mode == "restart":
            assert wait_idle(daemon._repository, 3)
            poll_once(daemon)
            assert wait_idle(daemon._repository, 3)
            poll_once(daemon)
            assert wait_idle(daemon._repository, 3)
        assert command.call_count == (0 if mode in {"stale", "unhealthy"} else 1)
        assert len(TelemetryJsonlWriter(tmp_path).self_test_attempts()) == 1
    finally:
        release.set()
        daemon.shutdown()


def test_invalid_cal_keeps_raw_evidence_but_not_test_attribution(tmp_path):
    bad = replace(_observation("CAL", 90, monotonic_ns=12_000_000_000), battery_voltage_v=None)
    online = _observation("OL", 100, monotonic_ns=13_000_000_000, wall_offset_sec=1)
    daemon = _daemon(tmp_path, (bad, online))
    daemon._publisher.handle_poll_failure = Mock()
    daemon._attribution.success(11.0)
    daemon.start()
    try:
        assert wait_idle(daemon._repository, 3)
        assert run_poll_iteration(daemon) == (True, False)
        assert poll_once(daemon).publication.event_class == BlackoutKind.ONLINE
        assert wait_idle(daemon._repository, 3)
    finally:
        daemon.shutdown()
    rows = [json.loads(line) for line in (tmp_path / "telemetry.jsonl").read_text().splitlines()]
    history = [json.loads(line) for line in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert rows[0]["status"] == "CAL" and rows[0]["battery_v"] is None
    assert history[0]["kind"] == "blackout"


@pytest.mark.parametrize("contents", [b"\xff", b"MONITOR ups 1 us\x00er password primary"])
def test_invalid_credentials_cancel_without_sticking_dispatch(tmp_path, monkeypatch, contents):
    path = tmp_path / "upsmon.conf"
    path.write_bytes(contents)
    monkeypatch.setattr(nut_self_test, "NUT_COMMAND_CONFIG_PATH", path)
    daemon = _daemon(tmp_path, ())
    daemon._self_test_dispatch.start(
        lambda: monitor._run_quick_self_test(lambda: daemon._self_test_dispatch.admit(lambda: True))
    )
    assert daemon._self_test_dispatch.outcome == DispatchOutcome.CANCELLED
    assert daemon._self_test_dispatch.collect() is None
    assert not daemon._self_test_dispatch.in_flight


@pytest.mark.parametrize("begin,end", [(10, 12), (22, 24)])
def test_response_spanning_attribution_boundary_is_real(tmp_path, monkeypatch, begin, end):
    clock = iter((begin * 1_000_000_000, end * 1_000_000_000))
    client = Mock()
    client.get_ups_vars.return_value = {
        "ups.status": "CAL",
        "battery.voltage": 13.3,
        "ups.load": 20.0,
        "input.voltage": 230.0,
    }
    observation = NutTelemetry(client, monotonic_clock_ns=lambda: next(clock)).read()
    assert observation.acquisition_start_ns == begin * 1_000_000_000
    assert observation.monotonic_ns == end * 1_000_000_000
    daemon = _daemon(tmp_path, (observation,))
    daemon._attribution.success(11.0)
    monkeypatch.setattr(safety, "runtime_minutes", lambda *_args: 3.0)
    assert poll_once(daemon).publication.virtual_status_token == "OB DISCHRG LB"
