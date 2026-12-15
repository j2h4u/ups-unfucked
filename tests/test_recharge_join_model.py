"""Bounded executable join contract; sequences are enumerated shortest first.

Events cover both arrival orders, missing polls and skipped live seconds. A joined
archive must affect the next published ETA. At most three events are explored;
wall-clock movement, concurrent calls and charger jitter are outside this model.
"""

from dataclasses import replace
from datetime import timedelta
from itertools import product

import pytest

from src.application.safety import SafetyInputs, calculate_safety, make_safety_publication
from src.domain.values import BlackoutKind
from src.virtual_ups_exporter import PollPublicationContext, VirtualUpsExporter
from tests.test_safety_freshness import _observation, _snapshot

EVENTS = ("archive", "bad_archive", "live", "gap", "missing")
SEQUENCES = [events for length in range(4) for events in product(EVENTS, repeat=length)]


def _expected_join(events):
    phase, archive, first, previous, joined, second = "live", False, None, None, False, 9
    for event in (*events, "live"):
        if event in {"archive", "bad_archive"}:
            if phase == "live":
                archive = event == "archive"
                phase = "live" if archive else "bad_live"
            elif phase == "bad_live":
                archive = event == "archive"
                phase = "live" if archive else "bad_live"
            elif phase == "archive":
                joined, phase = first == 10 and event == "archive", "settled"
        elif event == "missing":
            phase = "settled"
        else:
            second += 2 if event == "gap" else 1
            if phase in {"live", "bad_live"}:
                first = previous = second
                phase = "settled" if archive or phase == "bad_live" else "archive"
                joined = archive and first == 10
            elif phase == "archive":
                if second - previous != 1:
                    phase = "settled"
                previous = second
    return joined


@pytest.mark.parametrize("events", SEQUENCES)
def test_join_against_bounded_contract(tmp_path, events):
    start = _observation("OL CHRG", battery_pct=30.0)
    archive_last = replace(start, wall_time_utc=start.wall_time_utc + timedelta(seconds=9))
    snapshot = _snapshot()
    calculation = calculate_safety(
        inputs=SafetyInputs(13.3, 20.0, BlackoutKind.ONLINE, 5), snapshot=snapshot
    )
    output = tmp_path / "ups.dev"
    exporter = VirtualUpsExporter(virtual_ups_path=output, monotonic_clock=lambda: 0)
    second = 9

    def publish(at):
        observation = replace(
            start, wall_time_utc=start.wall_time_utc + timedelta(seconds=at), battery_pct=34.0
        )
        exporter.stage(PollPublicationContext(observation, snapshot, calculation, 1.0))
        exporter.publish(make_safety_publication(observation, calculation))

    for event in events:
        if event in {"archive", "bad_archive"}:
            archive_start = start if event == "archive" else replace(start, battery_voltage_v=None)
            exporter.restore_recharge_start(archive_start, archive_last)
        elif event == "missing":
            exporter.handle_poll_failure(ConnectionError("missing"))
        else:
            second += 2 if event == "gap" else 1
            publish(second)

    # The next observation can complete an archive-first join, too.
    second += 1
    publish(second)
    runtime = int(
        next(
            line.split(": ")[1]
            for line in output.read_text().splitlines()
            if line.startswith("battery.recharge.runtime:")
        )
    )
    assert (runtime > 0) == _expected_join(events)


@pytest.mark.parametrize(
    "events",
    [events for length in range(3) for events in product(("archive", "live"), repeat=length)],
)
def test_invalid_cycle_always_starts_new_slope(tmp_path, events):
    start = _observation("OL CHRG", battery_pct=30.0)
    archive_last = replace(start, wall_time_utc=start.wall_time_utc + timedelta(seconds=9))
    snapshot = _snapshot()
    calculation = calculate_safety(
        inputs=SafetyInputs(13.3, 20.0, BlackoutKind.ONLINE, 5), snapshot=snapshot
    )
    output = tmp_path / "ups.dev"
    exporter = VirtualUpsExporter(virtual_ups_path=output, monotonic_clock=lambda: 0)

    def publish(second, percent):
        observation = replace(
            start,
            wall_time_utc=start.wall_time_utc + timedelta(seconds=second),
            battery_pct=percent,
        )
        exporter.stage(PollPublicationContext(observation, snapshot, calculation, 1.0))
        exporter.publish(make_safety_publication(observation, calculation))
        return int(
            next(
                line.split(": ")[1]
                for line in output.read_text().splitlines()
                if line.startswith("battery.recharge.runtime:")
            )
        )

    for index, event in enumerate(events):
        if event == "archive":
            exporter.restore_recharge_start(start, archive_last)
        else:
            publish(10 + index, 34)
    invalid = replace(start, raw_status="OB", battery_voltage_v=None)
    exporter.handle_poll_failure(ValueError("invalid"), observation=invalid)
    assert publish(20, 36) == 0
    assert publish(22, 38) == 62
