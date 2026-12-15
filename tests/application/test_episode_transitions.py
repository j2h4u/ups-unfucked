"""Bounded, contract-derived checks of episode selection and persistence."""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from itertools import product
from pathlib import Path
from threading import Event as Signal
from types import SimpleNamespace

import pytest

from src.adapters.battery_history import BatteryHistory
from src.adapters.telemetry_evidence import evidence_from_row
from src.adapters.telemetry_jsonl import TelemetryJsonlWriter
from src.application.episode_tracker import EpisodePhase, EpisodeTracker
from src.domain.values import BlackoutKind, PhysicalObservation
from src.runtime_repository import RuntimeRepository
from tests.repository_wait import wait_idle
from tests.test_runtime_cutover import _Model


@dataclass(frozen=True)
class Event:
    status: str
    percent: float | None
    kind: BlackoutKind


REAL = BlackoutKind.BLACKOUT_REAL
TEST = BlackoutKind.BLACKOUT_TEST
ONLINE = BlackoutKind.ONLINE
UNKNOWN = BlackoutKind.UNKNOWN
EVENTS = (
    Event("OB", 90, REAL),
    Event("OL CAL", 90, TEST),
    Event("OL CHRG", 80, ONLINE),
    Event("OL", 100, ONLINE),
    Event("OL", None, ONLINE),
    Event("unknown", None, UNKNOWN),
    Event("OL", 90, REAL),  # active classification without an active status is ignored
)


def observation(event: Event, second: int) -> PhysicalObservation:
    return PhysicalObservation(
        monotonic_ns=second,
        wall_time_utc=datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=second),
        raw_status=event.status,
        battery_voltage_v=13.0,
        load_percent=20.0,
        input_voltage_v=0.0 if "OB" in event.status.split() else 230.0,
        battery_pct=event.percent,
        runtime_s=600.0,
        output_v=230.0,
    )


def step(
    phase: str, deadline: int | None, event: Event, at: int
) -> tuple[str, int | None, bool, bool]:
    """Independent transition relation: phase, deadline, closure, selected row."""
    flags = set(event.status.split())
    if event.kind in (REAL, TEST) and flags.intersection({"OB", "CAL"}):
        return "DISCHARGE", None, False, True
    if event.kind != ONLINE:
        return phase, deadline, False, False
    closing = phase == "DISCHARGE"
    if phase in ("DISCHARGE", "RECHARGE"):
        if event.percent is not None and event.percent < 100:
            return "RECHARGE", None, closing, True
        if event.percent == 100:
            return "POST_FULL", at + 2, closing, True
        return "QUIET", None, closing, True
    return tail_step(phase, deadline, event, at)


def tail_step(
    phase: str, deadline: int | None, event: Event, at: int
) -> tuple[str, int | None, bool, bool]:
    if phase == "POST_FULL" and event.percent is not None and event.percent < 100:
        return "RECHARGE", None, False, True
    if phase == "POST_FULL" and deadline is not None and at <= deadline:
        return "POST_FULL", deadline, False, True
    return "QUIET", None, False, False


def test_generated_short_sequences_match_contract() -> None:
    covered: set[tuple[str, str]] = set()
    # Shortest first makes the first failing trace a minimal-length reproducer.
    for length in range(6):
        for sequence in product(EVENTS, repeat=length):
            tracker = EpisodeTracker(silent_window_sec=2)
            phase, deadline = "QUIET", None
            assert tracker.phase == EpisodePhase.QUIET
            for at, event in enumerate(sequence):
                before = phase
                phase, deadline, closes, selected = step(phase, deadline, event, at)
                update = tracker.observe(observation(event, at), event.kind)
                assert tracker.phase.name == phase, sequence
                assert (update.completed is not None) == closes, sequence
                # Quiet prehistory can be emitted on the first discharge.
                assert bool(update.rows) == selected, sequence
                covered.add((before, phase))
    assert covered == {
        ("QUIET", "QUIET"),
        ("QUIET", "DISCHARGE"),
        ("DISCHARGE", "DISCHARGE"),
        ("DISCHARGE", "RECHARGE"),
        ("DISCHARGE", "POST_FULL"),
        ("DISCHARGE", "QUIET"),
        ("RECHARGE", "RECHARGE"),
        ("RECHARGE", "DISCHARGE"),
        ("RECHARGE", "POST_FULL"),
        ("RECHARGE", "QUIET"),
        ("POST_FULL", "POST_FULL"),
        ("POST_FULL", "DISCHARGE"),
        ("POST_FULL", "RECHARGE"),
        ("POST_FULL", "QUIET"),
    }


@pytest.mark.parametrize("first,second", [(REAL, TEST), (TEST, REAL)])
def test_generated_persistence_retry_and_restore(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first: BlackoutKind, second: BlackoutKind
) -> None:
    monkeypatch.setattr("src.runtime_repository._RETRY_SECONDS", 0.01)
    failed, recover, rows_written = Signal(), Signal(), Signal()
    original_episode = BatteryHistory.episode
    original_rows = TelemetryJsonlWriter.persist_rows
    count = 0

    def episode(history, records, *, physical_kind=None):
        if not recover.is_set():
            failed.set()
            raise OSError("temporary summary failure")
        return original_episode(history, records, physical_kind=physical_kind)

    def persist_rows(writer, update):
        nonlocal count
        original_rows(writer, update)
        count += len(update.rows)
        if count >= 4:
            rows_written.set()

    monkeypatch.setattr(BatteryHistory, "episode", episode)
    monkeypatch.setattr(TelemetryJsonlWriter, "persist_rows", persist_rows)
    model = _Model()
    repository = RuntimeRepository(
        SimpleNamespace(model_dir=tmp_path, ema_window_sec=2),
        model,
        on_error=lambda error: None,
        clear_error=lambda: None,
        restore_recharge=lambda start, last: None,
    )
    events = (
        Event("OB" if first == REAL else "CAL", 90, first),
        Event("OL CHRG", 80, ONLINE),
        Event("OB" if second == REAL else "CAL", 85, second),
        Event("OL CHRG", 75, ONLINE),
    )
    repository.start()
    try:
        for at, event in enumerate(events):
            repository.observe(observation(event, at), event.kind, at, True)
        assert failed.wait(5)
        assert rows_written.wait(5)
        assert not repository.learning_allowed
        recover.set()
        assert wait_idle(repository, 5)
    finally:
        recover.set()
        repository.stop()
    rows = [json.loads(line) for line in (tmp_path / "telemetry.jsonl").read_text().splitlines()]
    assert [row["status"] for row in rows] == [event.status for event in events]
    history = [json.loads(line) for line in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert [row["kind"] for row in history] == [
        "blackout" if kind == REAL else "self_test" for kind in (first, second)
    ]
    restored = EpisodeTracker()
    restored.restore(
        tuple(evidence_from_row(row) for row in TelemetryJsonlWriter(tmp_path).restore_records())
    )
    assert restored.phase == EpisodePhase.RECHARGE
    next_update = restored.observe(observation(Event("OL CHRG", 76, ONLINE), 4), ONLINE)
    assert next_update.rows and next_update.completed is None
