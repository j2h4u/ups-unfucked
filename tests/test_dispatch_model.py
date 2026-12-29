"""Bounded A3 attribution model; all event sequences through length four.

The command succeeds at monotonic second 11. Events carry acquisition times,
not delivery times. A gap stands for a failed poll. No concurrency or restart
is modeled here; dispatch admission is exercised separately.
"""

from itertools import product
from unittest.mock import Mock

from src.application.self_test_attribution import SelfTestAttribution
from src.domain.safety_policy import decide_unlatched_safety_status
from src.domain.values import BlackoutKind
from src.self_test_dispatch import DispatchOutcome, DispatchPhase, SelfTestDispatch
from tests.monitor_steps import poll_once
from tests.test_runtime_cutover import _daemon, _observation


def _step(episode, marker, event):
    if event == "gap" or event == "unknown":
        return ("real" if episode == "test" else episode), False, None
    if event == "online":
        return None, marker, BlackoutKind.ONLINE
    if event == "hard":
        return "real", False, BlackoutKind.BLACKOUT_REAL
    acquired = {"early": 10, "start": 11, "edge": 23, "late": 24}[event]
    if episode is None:
        episode = "test" if marker and 11 <= acquired <= 23 else "real"
    return (
        episode,
        False,
        (BlackoutKind.BLACKOUT_TEST if episode == "test" else BlackoutKind.BLACKOUT_REAL),
    )


def test_bounded_attribution_sequences(tmp_path):
    events = ("gap", "unknown", "online", "hard", "early", "start", "edge", "late")
    daemon = _daemon(tmp_path, ())
    daemon._publisher.handle_poll_failure = Mock()
    seen = set()
    for length in range(1, 5):
        for sequence in product(events, repeat=length):
            daemon._attribution = SelfTestAttribution()
            daemon._attribution.success(11.0)
            episode, marker = None, True
            for event in sequence:
                episode, marker, expected = _step(episode, marker, event)
                if event == "gap":
                    daemon._reset_acquisition()
                    daemon._handle_poll_failure(OSError("gap"))
                    continue
                status, acquired = {
                    "unknown": ("", 12),
                    "online": ("OL", 12),
                    "hard": ("OB", 12),
                    "early": ("CAL", 10),
                    "start": ("CAL", 11),
                    "edge": ("CAL", 23),
                    "late": ("CAL", 24),
                }[event]
                actual = daemon._classify_physical_observation(
                    _observation(status, 90, monotonic_ns=acquired * 1_000_000_000)
                )
                assert actual == (expected or BlackoutKind.UNKNOWN), sequence
                seen.add((event, actual))
    assert ("early", BlackoutKind.BLACKOUT_REAL) in seen
    assert ("edge", BlackoutKind.BLACKOUT_TEST) in seen
    # The tempting mutant omits the lower acquisition-time bound.
    assert _step(None, True, "early")[2] != BlackoutKind.BLACKOUT_TEST


def test_pre_completion_sample_changes_next_real_safety_decision(tmp_path):
    observations = (
        _observation("CAL", 90, monotonic_ns=10_000_000_000),
        _observation("CAL", 90, monotonic_ns=12_000_000_000),
    )
    daemon = _daemon(tmp_path, observations)
    daemon._self_test_dispatch._monotonic = lambda: 11.0
    daemon._self_test_dispatch.start(lambda: daemon._self_test_dispatch.admit(lambda: True))
    first = poll_once(daemon)
    second = poll_once(daemon)
    assert first.calculation.event_class == BlackoutKind.BLACKOUT_REAL
    assert second.calculation.event_class == BlackoutKind.BLACKOUT_REAL
    assert decide_unlatched_safety_status(second.calculation.event_class, 3, 5) != (
        decide_unlatched_safety_status(BlackoutKind.BLACKOUT_TEST, 3, 5)
    )


def test_gap_during_test_makes_next_cal_real(tmp_path):
    observations = (
        _observation("CAL", 90, monotonic_ns=12_000_000_000),
        _observation("CAL", 89, monotonic_ns=13_000_000_000),
    )
    daemon = _daemon(tmp_path, observations)
    daemon._publisher.handle_poll_failure = Mock()
    daemon._self_test_dispatch._monotonic = lambda: 11.0
    daemon._self_test_dispatch.start(lambda: daemon._self_test_dispatch.admit(lambda: True))
    assert poll_once(daemon).calculation.event_class == BlackoutKind.BLACKOUT_TEST
    daemon._reset_acquisition()
    daemon._handle_poll_failure(OSError("gap"))
    result = poll_once(daemon)
    assert result.calculation.event_class == BlackoutKind.BLACKOUT_REAL
    assert decide_unlatched_safety_status(result.calculation.event_class, 3, 5).modeled_lb


def test_dispatch_outcomes_and_single_use():
    for admitted, fails, revoked in product((False, True), repeat=3):
        dispatch = SelfTestDispatch(lambda: 11.0)

        def command():
            if admitted:
                assert dispatch.admit(lambda: True)
            if revoked:
                dispatch.revoke()
            if fails:
                raise RuntimeError("command failure")

        dispatch.start(command)
        expected = (
            DispatchOutcome.CANCELLED
            if not admitted
            else DispatchOutcome.UNCERTAIN
            if fails
            else DispatchOutcome.SUCCESS
        )
        assert dispatch.phase == DispatchPhase.RESULT
        assert dispatch.outcome == expected
        assert dispatch.collect() == (11.0 if admitted and not fails and not revoked else None)
        assert dispatch.phase == DispatchPhase.IDLE
        assert dispatch.collect() is None


def test_stale_admission_cannot_start_command():
    dispatch = SelfTestDispatch(lambda: 11.0)

    def command():
        assert not dispatch.admit(lambda: False)
        raise RuntimeError("cancelled")

    dispatch.start(command)
    assert dispatch.outcome == DispatchOutcome.CANCELLED
    assert dispatch.collect() is None


def test_generated_dispatch_sequences():
    events = ("admit", "stale", "revoke")
    for length in range(1, 5):
        for sequence in product(events, repeat=length):
            dispatch = SelfTestDispatch(lambda: 11.0)
            model_admitted = False
            model_revoked = False

            def command():
                nonlocal model_admitted, model_revoked
                for event in sequence:
                    if event == "revoke":
                        dispatch.revoke()
                        model_revoked = True
                    else:
                        expected = event == "admit" and not model_admitted
                        assert dispatch.admit(lambda: event == "admit") == expected, sequence
                        model_admitted |= expected

            dispatch.start(command)
            assert dispatch.outcome == (
                DispatchOutcome.SUCCESS if model_admitted else DispatchOutcome.CANCELLED
            ), sequence
            assert dispatch.collect() == (11.0 if model_admitted and not model_revoked else None), (
                sequence
            )
            assert dispatch.collect() is None
