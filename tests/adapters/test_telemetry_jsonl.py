import json
from collections import deque
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import src.adapters.minimal_event_file as minimal_event_file
import src.adapters.telemetry_jsonl as telemetry_jsonl
from src.adapters.telemetry_evidence import evidence_from_row, evidence_row
from src.adapters.telemetry_jsonl import TelemetryJsonlWriter
from src.application.episode_tracker import EpisodePhase, EpisodeTracker
from src.application.feedback import closed_episodes, learning_evidence
from src.domain.model_feedback import extract_ir_observation
from src.domain.values import BlackoutKind, PhysicalObservation


def _observation(
    status: str, battery_pct: float | None, *, offset_sec: int = 0
) -> PhysicalObservation:
    return PhysicalObservation(
        monotonic_ns=1,
        wall_time_utc=datetime(2026, 8, 22, tzinfo=timezone.utc) + timedelta(seconds=offset_sec),
        raw_status=status,
        battery_voltage_v=13.3,
        load_percent=20.0,
        input_voltage_v=0.0 if status.startswith("OB") else 230.0,
        battery_pct=battery_pct,
        runtime_s=600.0,
        output_v=230.0,
    )


def _lines(root: Path) -> list[dict[str, object]]:
    return [json.loads(line) for line in (root / "telemetry.jsonl").read_text().splitlines()]


def test_replay_preserves_old_fractional_timestamp_nulls_and_bytes(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.jsonl"
    original = (
        b'{"at":"2026-01-01T00:00:00.125Z","battery_v":null,"battery_pct":null,'
        b'"runtime_s":null,"load_pct":null,"input_v":0,"output_v":null,"status":"OB"}\n'
    )
    path.write_bytes(original)
    writer = TelemetryJsonlWriter(tmp_path)
    evidence = evidence_from_row(writer.restore_records()[0])
    assert evidence.timestamp == "2026-01-01T00:00:00.125Z"
    assert evidence.battery_voltage_v is None
    assert evidence_row(evidence)["input_v"] == 0
    assert path.read_bytes() == original
    assert not hasattr(evidence, "monotonic_ns")


def test_neutral_sample_bridges_replay_but_not_repair_or_ir() -> None:
    rows = tuple(
        _sample(_observation(status, 80.0, offset_sec=index))
        for index, status in enumerate(("OB", "UNKNOWN", "OL"))
    )
    evidence = tuple(evidence_from_row(row) for row in rows)
    assert len(closed_episodes(evidence)) == 1
    assert telemetry_jsonl._closed_episodes(rows) == []
    assert extract_ir_observation(learning_evidence(evidence)) is None


class _Writer:
    """Exercise the tracker and persistence together without a worker thread."""

    def __init__(self, path: Path, *, silent_window_sec: float | None = None) -> None:
        self.storage = TelemetryJsonlWriter(path)
        self.tracker = EpisodeTracker(silent_window_sec=silent_window_sec)
        self.tracker.restore(
            tuple(evidence_from_row(row) for row in self.storage.restore_records())
        )
        self.completed = deque()

    def write(self, observation: PhysicalObservation, kind: BlackoutKind) -> bool:
        update = self.tracker.observe(observation, kind)
        self.storage.persist_rows(update)
        self.storage.persist_summary(update)
        if update.completed is not None:
            self.completed.append(update.completed)
        return bool(update.rows)

    def take_completed_episode(self):
        return self.completed.popleft() if self.completed else None

    def recharge_start(self):
        return self.tracker.recharge_start()


def _sample(observation: PhysicalObservation) -> dict[str, object]:
    return dict(
        minimal_event_file.sample(
            observation.wall_time_utc.isoformat().replace("+00:00", "Z"),
            observation.battery_voltage_v,
            observation.battery_pct,
            observation.runtime_s,
            observation.load_percent,
            observation.input_voltage_v,
            observation.output_v,
            observation.raw_status,
        )
    )


def test_memory_tracker_closes_episode_without_waiting_for_storage() -> None:
    tracker = EpisodeTracker(silent_window_sec=3)
    assert tracker.phase is EpisodePhase.QUIET
    assert not tracker.observe(_observation("OL", 100, offset_sec=0), BlackoutKind.ONLINE).rows
    event = tracker.observe(_observation("OB", 90, offset_sec=1), BlackoutKind.BLACKOUT_REAL)
    assert tracker.phase is EpisodePhase.DISCHARGE
    closed = tracker.observe(_observation("OL CHRG", 80, offset_sec=2), BlackoutKind.ONLINE)
    assert tracker.phase is EpisodePhase.RECHARGE
    assert [row.raw_status for row in event.rows] == ["OL", "OB"]
    assert closed.completed is not None
    assert [row.raw_status for row in closed.completed] == ["OL", "OB", "OL CHRG"]
    assert tracker.observe(_observation("OL CHRG", 81, offset_sec=3), BlackoutKind.ONLINE).rows
    tracker.observe(_observation("OL", 100, offset_sec=4), BlackoutKind.ONLINE)
    assert tracker.phase is EpisodePhase.POST_FULL
    tracker.observe(_observation("OL", 100, offset_sec=8), BlackoutKind.ONLINE)
    assert tracker.phase is EpisodePhase.QUIET


def test_memory_tracker_restores_active_tail_and_recharge() -> None:
    original = EpisodeTracker()
    event = original.observe(_observation("OB", 90), BlackoutKind.BLACKOUT_TEST)
    restored = EpisodeTracker()
    restored.restore(event.rows)
    assert restored.phase is EpisodePhase.DISCHARGE
    closed = restored.observe(_observation("OL CHRG", 80, offset_sec=1), BlackoutKind.ONLINE)
    assert closed.completed is not None
    assert closed.kind == BlackoutKind.BLACKOUT_REAL
    resumed = EpisodeTracker()
    resumed.restore(closed.rows)
    assert resumed.phase is EpisodePhase.RECHARGE
    assert resumed.recharge_start() is not None
    assert resumed.recharge_last() is not None
    assert resumed.observe(_observation("OL CHRG", 81, offset_sec=2), BlackoutKind.ONLINE).rows


def test_persist_retry_does_not_repeat_raw_rows_after_summary_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = TelemetryJsonlWriter(tmp_path)
    tracker = EpisodeTracker()
    writer.persist_rows(tracker.observe(_observation("OB", 90), BlackoutKind.BLACKOUT_REAL))
    closed = tracker.observe(_observation("OL", 100, offset_sec=1), BlackoutKind.ONLINE)
    original = writer._history.episode
    monkeypatch.setattr(
        writer._history, "episode", lambda *a, **k: (_ for _ in ()).throw(OSError())
    )
    writer.persist_rows(closed)
    with pytest.raises(OSError):
        writer.persist_summary(closed)
    monkeypatch.setattr(writer._history, "episode", original)
    writer.persist_summary(closed)
    assert len(_lines(tmp_path)) == 2
    assert len(writer.event_kinds()) == 1


def test_ordered_backlog_keeps_test_provenance_after_summary_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = TelemetryJsonlWriter(tmp_path)
    tracker = EpisodeTracker()
    first = tracker.observe(_observation("OB", 90), BlackoutKind.BLACKOUT_REAL)
    first_end = tracker.observe(_observation("OL", 95, offset_sec=1), BlackoutKind.ONLINE)
    second = tracker.observe(_observation("CAL", 90, offset_sec=2), BlackoutKind.BLACKOUT_TEST)
    second_end = tracker.observe(_observation("OL", 95, offset_sec=3), BlackoutKind.ONLINE)
    writer.persist_rows(first)
    episode = writer._history.episode
    monkeypatch.setattr(
        writer._history, "episode", lambda *a, **k: (_ for _ in ()).throw(OSError())
    )
    writer.persist_rows(first_end)
    with pytest.raises(OSError):
        writer.persist_summary(first_end)
    monkeypatch.setattr(writer._history, "episode", episode)
    writer.persist_summary(first_end)
    for update in (second, second_end):
        writer.persist_rows(update)
        writer.persist_summary(update)
    assert len(_lines(tmp_path)) == 4
    assert [
        row["kind"]
        for row in map(json.loads, (tmp_path / "history.jsonl").read_text().splitlines())
    ] == ["blackout", "self_test"]


def test_restore_records_surfaces_corrupt_telemetry(tmp_path: Path) -> None:
    (tmp_path / "telemetry.jsonl").write_text("invalid\n")
    writer = TelemetryJsonlWriter(tmp_path)
    with pytest.raises(OSError, match="restore"):
        writer.restore_records()


def test_corrupt_history_does_not_block_raw_restore_or_later_raw_writes(tmp_path: Path) -> None:
    tracker = EpisodeTracker()
    initial = tracker.observe(_observation("OB", 90), BlackoutKind.BLACKOUT_REAL)
    terminal = tracker.observe(_observation("OL", 95, offset_sec=1), BlackoutKind.ONLINE)
    minimal_event_file.append_many(
        tmp_path / "telemetry.jsonl", (evidence_row(row) for row in (*initial.rows, *terminal.rows))
    )
    history = tmp_path / "history.jsonl"
    history.write_text("invalid\n")
    writer = TelemetryJsonlWriter(tmp_path)
    assert len(writer.restore_records()) == 2
    with pytest.raises(ValueError):
        writer.retry_reconciliation()
    recharge = tracker.observe(_observation("OL CHRG", 96, offset_sec=2), BlackoutKind.ONLINE)
    writer.persist_rows(recharge)
    assert len(_lines(tmp_path)) == 3
    history.write_text("")
    writer.retry_reconciliation()
    assert writer.event_kinds() == {"2026-08-22T00:00:00Z": "blackout"}


def test_restart_recovers_all_proven_outages_without_prior_history(tmp_path: Path) -> None:
    observations = [
        _observation("OB", 90, offset_sec=0),
        _observation("OL", 95, offset_sec=1),
        _observation("OB", 90, offset_sec=2),
        _observation("OL", 95, offset_sec=3),
    ]
    minimal_event_file.append_many(tmp_path / "telemetry.jsonl", map(_sample, observations))
    TelemetryJsonlWriter(tmp_path)
    TelemetryJsonlWriter(tmp_path)
    rows = [json.loads(line) for line in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert [row["at"] for row in rows] == ["2026-08-22T00:00:00Z", "2026-08-22T00:00:02Z"]


def test_writer_records_blackout_recharge_and_one_terminal_sample(tmp_path: Path) -> None:
    writer = _Writer(tmp_path)
    blackout = _observation("OB DISCHRG", 40.0)
    online = _observation("OL CHRG", 80.0)
    full = _observation("OL", 100.0)

    assert writer.write(blackout, BlackoutKind.BLACKOUT_REAL)
    assert writer.write(blackout, BlackoutKind.BLACKOUT_TEST)
    assert writer.write(online, BlackoutKind.ONLINE)
    assert writer.write(full, BlackoutKind.ONLINE)
    assert not writer.write(full, BlackoutKind.ONLINE)

    rows = _lines(tmp_path)
    assert len(rows) == 4
    assert all(len(row) == 8 for row in rows)
    assert rows[-1]["battery_pct"] == 100.0
    completed = writer.take_completed_episode()
    assert completed is not None
    assert completed[-1].raw_status == "OL CHRG"
    assert writer.take_completed_episode() is None


def test_full_online_start_is_silent_but_recharge_restart_is_recorded(tmp_path: Path) -> None:
    writer = _Writer(tmp_path)
    assert not writer.write(_observation("OL", 100.0), BlackoutKind.ONLINE)
    assert not writer.write(_observation("OL CHRG", 99.0), BlackoutKind.ONLINE)
    assert not writer.write(_observation("OL", 100.0), BlackoutKind.ONLINE)
    assert not (tmp_path / "telemetry.jsonl").exists()


def test_silent_online_samples_are_time_bounded_and_flush_before_event(tmp_path: Path) -> None:
    writer = _Writer(tmp_path, silent_window_sec=3)

    for offset_sec in (2, 0, 1, 3, 4, 5):
        assert not writer.write(
            _observation("OL", 100.0, offset_sec=offset_sec), BlackoutKind.ONLINE
        )

    event = _observation("OB DISCHRG", 90.0, offset_sec=6)
    assert writer.write(event, BlackoutKind.BLACKOUT_REAL)

    rows = _lines(tmp_path)
    assert [row["at"] for row in rows] == [
        f"2026-08-22T00:00:0{offset_sec}Z" for offset_sec in range(2, 7)
    ]


def test_recorded_recharge_clears_silent_samples_without_duplicates(tmp_path: Path) -> None:
    writer = _Writer(tmp_path, silent_window_sec=120)
    assert not writer.write(_observation("OL", 100.0, offset_sec=0), BlackoutKind.ONLINE)
    charging = _observation("OL CHRG", 80.0, offset_sec=1)
    full = _observation("OL", 100.0, offset_sec=2)
    event = _observation("OB DISCHRG", 90.0, offset_sec=3)

    assert not writer.write(charging, BlackoutKind.ONLINE)
    assert not writer.write(full, BlackoutKind.ONLINE)
    assert writer.write(event, BlackoutKind.BLACKOUT_REAL)

    rows = _lines(tmp_path)
    assert [row["at"] for row in rows] == [
        "2026-08-22T00:00:00Z",
        "2026-08-22T00:00:01Z",
        "2026-08-22T00:00:02Z",
        "2026-08-22T00:00:03Z",
    ]


def test_silent_context_flushes_before_recharge_precursor_and_cal(tmp_path: Path) -> None:
    writer = _Writer(tmp_path, silent_window_sec=120)
    for offset_sec in (2, 0, 1):
        assert not writer.write(
            _observation("OL", 100.0, offset_sec=offset_sec), BlackoutKind.ONLINE
        )

    precursor = _observation("OL", 99.0, offset_sec=3)
    calibration = _observation("CAL", 99.0, offset_sec=4)
    assert not writer.write(precursor, BlackoutKind.ONLINE)
    assert writer.write(calibration, BlackoutKind.BLACKOUT_TEST)

    assert [row["at"] for row in _lines(tmp_path)] == [
        "2026-08-22T00:00:00Z",
        "2026-08-22T00:00:01Z",
        "2026-08-22T00:00:02Z",
        "2026-08-22T00:00:03Z",
        "2026-08-22T00:00:04Z",
    ]


def test_online_charge_drop_before_status_change_keeps_response_context(tmp_path: Path) -> None:
    writer = _Writer(tmp_path, silent_window_sec=120)
    for offset_sec in range(31):
        observation = _observation("OL", 100.0, offset_sec=offset_sec)
        observation = replace(observation, battery_voltage_v=13.7, load_percent=19.0)
        assert not writer.write(observation, BlackoutKind.ONLINE)

    precursor = _observation("OL", 99.0, offset_sec=31)
    blackout = tuple(
        _observation("OB DISCHRG", 99.0, offset_sec=offset_sec) for offset_sec in range(32, 35)
    )
    restored = _observation("OL", 100.0, offset_sec=35)
    assert not writer.write(
        replace(precursor, battery_voltage_v=13.0, load_percent=19.0), BlackoutKind.ONLINE
    )
    for observation in (*blackout, restored):
        observation = replace(observation, battery_voltage_v=13.0, load_percent=19.0)
        assert writer.write(
            observation,
            BlackoutKind.BLACKOUT_REAL if "OB" in observation.raw_status else BlackoutKind.ONLINE,
        )

    history = json.loads((tmp_path / "history.jsonl").read_text())
    assert history["pre_v"] == 13.7
    assert history["early_v"] == 13.0
    assert history["sag_v"] == 0.7
    assert history["load_pct"] == 19.0


def test_full_online_keeps_recording_for_tail_then_buffers_silently(tmp_path: Path) -> None:
    writer = _Writer(tmp_path, silent_window_sec=3)
    assert writer.write(_observation("OB DISCHRG", 90.0, offset_sec=0), BlackoutKind.BLACKOUT_REAL)
    assert writer.write(_observation("OL", 100.0, offset_sec=1), BlackoutKind.ONLINE)
    assert writer.write(_observation("OL", 100.0, offset_sec=2), BlackoutKind.ONLINE)
    assert writer.write(_observation("OL", 100.0, offset_sec=4), BlackoutKind.ONLINE)
    assert not writer.write(_observation("OL", 100.0, offset_sec=5), BlackoutKind.ONLINE)
    assert not writer.write(_observation("OL", 100.0, offset_sec=6), BlackoutKind.ONLINE)

    assert writer.write(_observation("OB DISCHRG", 90.0, offset_sec=7), BlackoutKind.BLACKOUT_REAL)
    assert [row["at"] for row in _lines(tmp_path)] == [
        f"2026-08-22T00:00:0{offset_sec}Z" for offset_sec in (0, 1, 2, 4, 5, 6, 7)
    ]


def test_below_full_relapse_restarts_post_full_tail(tmp_path: Path) -> None:
    writer = _Writer(tmp_path, silent_window_sec=3)
    assert writer.write(_observation("OB DISCHRG", 90.0, offset_sec=0), BlackoutKind.BLACKOUT_REAL)
    assert writer.write(_observation("OL", 100.0, offset_sec=1), BlackoutKind.ONLINE)
    assert writer.write(_observation("OL", 100.0, offset_sec=2), BlackoutKind.ONLINE)
    assert writer.write(_observation("OL", 99.0, offset_sec=3), BlackoutKind.ONLINE)
    assert writer.write(_observation("OL", 100.0, offset_sec=4), BlackoutKind.ONLINE)
    assert writer.write(_observation("OL", 100.0, offset_sec=6), BlackoutKind.ONLINE)
    assert not writer.write(_observation("OL", 100.0, offset_sec=8), BlackoutKind.ONLINE)

    assert writer.write(_observation("OB DISCHRG", 90.0, offset_sec=9), BlackoutKind.BLACKOUT_REAL)
    assert [row["at"] for row in _lines(tmp_path)] == [
        f"2026-08-22T00:00:0{offset_sec}Z" for offset_sec in (0, 1, 2, 3, 4, 6, 8, 9)
    ]


def test_event_during_post_full_tail_resets_episode_without_duplicates(tmp_path: Path) -> None:
    writer = _Writer(tmp_path, silent_window_sec=3)
    assert writer.write(_observation("OB DISCHRG", 90.0, offset_sec=0), BlackoutKind.BLACKOUT_REAL)
    assert writer.write(_observation("OL", 100.0, offset_sec=1), BlackoutKind.ONLINE)
    assert writer.write(_observation("OL", 100.0, offset_sec=2), BlackoutKind.ONLINE)
    assert writer.write(_observation("CAL", 100.0, offset_sec=3), BlackoutKind.BLACKOUT_TEST)
    assert writer.write(_observation("OL", 100.0, offset_sec=4), BlackoutKind.ONLINE)
    assert writer.write(_observation("OL", 100.0, offset_sec=6), BlackoutKind.ONLINE)
    assert not writer.write(_observation("OL", 100.0, offset_sec=8), BlackoutKind.ONLINE)

    assert writer.write(_observation("OB DISCHRG", 90.0, offset_sec=9), BlackoutKind.BLACKOUT_REAL)
    assert [row["at"] for row in _lines(tmp_path)] == [
        f"2026-08-22T00:00:0{offset_sec}Z" for offset_sec in (0, 1, 2, 3, 4, 6, 8, 9)
    ]


def test_silent_online_remains_disk_silent_without_event(tmp_path: Path) -> None:
    writer = _Writer(tmp_path, silent_window_sec=120)
    for offset_sec in range(4):
        assert not writer.write(
            _observation("OL", 100.0, offset_sec=offset_sec), BlackoutKind.ONLINE
        )

    assert not (tmp_path / "telemetry.jsonl").exists()


def test_pre_event_batch_uses_one_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import time

    writer = _Writer(tmp_path, silent_window_sec=120)
    for offset in range(121):
        writer.write(_observation("OL", 100.0, offset_sec=offset), BlackoutKind.ONLINE)
    calls = []
    real_fsync = os.fsync

    def slow_fsync(fd: int) -> None:
        calls.append(fd)
        time.sleep(0.005)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", slow_fsync)
    started = time.monotonic()
    writer.write(_observation("OB", 90.0, offset_sec=121), BlackoutKind.BLACKOUT_REAL)
    elapsed = time.monotonic() - started
    assert len(calls) == 1
    assert elapsed >= 0.005
    assert len(_lines(tmp_path)) == 122


def test_torn_tail_is_preserved_and_not_joined_to_new_sample(tmp_path: Path, caplog) -> None:
    path = tmp_path / "telemetry.jsonl"
    path.write_bytes(b'{"at":')
    writer = _Writer(tmp_path)
    writer.write(_observation("OB", 90.0), BlackoutKind.BLACKOUT_REAL)
    assert len(_lines(tmp_path)) == 1
    assert next(tmp_path.glob("telemetry-torn-*.bin")).read_bytes() == b'{"at":'
    assert "Incomplete telemetry assessment" in caplog.text


def test_batch_sync_failure_rolls_back_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    writer = _Writer(tmp_path, silent_window_sec=120)
    writer.write(_observation("OL", 100.0), BlackoutKind.ONLINE)
    update = writer.tracker.observe(
        _observation("OB", 90.0, offset_sec=1), BlackoutKind.BLACKOUT_REAL
    )
    real_fsync = os.fsync
    calls = 0

    def fail_once(fd):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("sync failed")
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_once)
    with pytest.raises(OSError, match="sync failed") as failure:
        writer.storage.persist_rows(update)
    assert type(failure.value) is OSError
    monkeypatch.setattr(os, "fsync", real_fsync)
    writer.storage.persist_rows(update)
    assert len(_lines(tmp_path)) == 2


def test_close_failure_after_commit_reports_uncertain_append(tmp_path, monkeypatch):
    import os

    from src.application.errors import UncertainAppendError

    writer = _Writer(tmp_path)
    update = writer.tracker.observe(_observation("OB", 90.0), BlackoutKind.BLACKOUT_REAL)
    close = os.close

    def fail_close(fd):
        close(fd)
        raise OSError("close failed")

    monkeypatch.setattr(os, "close", fail_close)
    with pytest.raises(UncertainAppendError, match="close outcome uncertain"):
        writer.storage.persist_rows(update)
    monkeypatch.setattr(os, "close", close)
    assert len(_lines(tmp_path)) == 1


def test_failed_rollback_sync_reports_uncertain_append(tmp_path, monkeypatch):
    import os

    from src.application.errors import UncertainAppendError

    writer = _Writer(tmp_path)
    update = writer.tracker.observe(_observation("OB", 90.0), BlackoutKind.BLACKOUT_REAL)
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("sync failed")))
    with pytest.raises(UncertainAppendError, match="rollback uncertain"):
        writer.storage.persist_rows(update)


def test_failed_pre_event_flush_preserves_unwritten_samples_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = _Writer(tmp_path, silent_window_sec=120)
    for offset_sec in range(2):
        assert not writer.write(
            _observation("OL", 100.0, offset_sec=offset_sec), BlackoutKind.ONLINE
        )

    real_append = telemetry_jsonl.append_many

    def append_fail(path: Path, records: object) -> None:
        raise OSError("full disk")

    monkeypatch.setattr(telemetry_jsonl, "append_many", append_fail)
    event = _observation("OB DISCHRG", 90.0, offset_sec=2)
    update = writer.tracker.observe(event, BlackoutKind.BLACKOUT_REAL)
    with pytest.raises(OSError, match="full disk"):
        writer.storage.persist_rows(update)

    monkeypatch.setattr(telemetry_jsonl, "append_many", real_append)
    writer.storage.persist_rows(update)
    assert [row["at"] for row in _lines(tmp_path)] == [
        "2026-08-22T00:00:00Z",
        "2026-08-22T00:00:01Z",
        "2026-08-22T00:00:02Z",
    ]


def test_rebooted_writer_closes_old_ob_tail_on_full_online_observation(tmp_path: Path) -> None:
    first = _Writer(tmp_path)
    assert first.write(_observation("OB DISCHRG", 40.0), BlackoutKind.BLACKOUT_REAL)

    rebooted = _Writer(tmp_path)
    assert rebooted.write(_observation("OL", 100.0, offset_sec=1), BlackoutKind.ONLINE)

    rows = _lines(tmp_path)
    assert [row["status"] for row in rows] == ["OB DISCHRG", "OL"]
    completed = rebooted.take_completed_episode()
    assert completed is not None
    assert [row.raw_status for row in completed] == ["OB DISCHRG", "OL"]
    assert rebooted.take_completed_episode() is None


def test_rebooted_writer_continues_ob_tail_without_duplicate_lines(tmp_path: Path) -> None:
    first = _Writer(tmp_path)
    assert first.write(_observation("OB DISCHRG", 40.0), BlackoutKind.BLACKOUT_REAL)

    rebooted = _Writer(tmp_path)
    assert rebooted.write(
        _observation("OB DISCHRG", 39.0, offset_sec=1), BlackoutKind.BLACKOUT_REAL
    )
    assert rebooted.write(_observation("OL", 100.0, offset_sec=2), BlackoutKind.ONLINE)

    rows = _lines(tmp_path)
    assert [row["status"] for row in rows] == ["OB DISCHRG", "OB DISCHRG", "OL"]
    assert len(rows) == 3


def test_restart_after_terminal_below_full_ol_does_not_resume_recharge(tmp_path: Path) -> None:
    writer = _Writer(tmp_path)
    assert writer.write(_observation("OB DISCHRG", 90.0), BlackoutKind.BLACKOUT_REAL)
    assert writer.write(_observation("OL", 99.0, offset_sec=1), BlackoutKind.ONLINE)
    before = _lines(tmp_path)

    rebooted = _Writer(tmp_path)
    assert not rebooted.write(_observation("OL", 98.0, offset_sec=2), BlackoutKind.ONLINE)
    assert _lines(tmp_path) == before


def test_restart_resumes_explicit_incomplete_recharge(tmp_path: Path) -> None:
    writer = _Writer(tmp_path)
    assert writer.write(_observation("OB DISCHRG", 90.0), BlackoutKind.BLACKOUT_REAL)
    assert writer.write(_observation("OL CHRG", 30.0, offset_sec=1), BlackoutKind.ONLINE)

    rebooted = _Writer(tmp_path)
    recharge_start = rebooted.recharge_start()
    assert recharge_start is not None
    assert recharge_start.battery_pct == 30.0
    assert rebooted.write(_observation("OL CHRG", 31.0, offset_sec=2), BlackoutKind.ONLINE)

    assert [row["battery_pct"] for row in _lines(tmp_path)] == [90.0, 30.0, 31.0]


def test_restart_recharge_start_does_not_cross_observation_gap(tmp_path: Path) -> None:
    rows = [_observation("OL CHRG", 30, offset_sec=1), _observation("OL CHRG", 31, offset_sec=5)]
    minimal_event_file.append_many(tmp_path / "telemetry.jsonl", map(_sample, rows))
    start = _Writer(tmp_path).recharge_start()
    assert start is not None and start.battery_pct == 31


def test_startup_does_not_replay_historical_fragments_before_newer_history(
    tmp_path: Path,
) -> None:
    fragments = [
        _observation("OB DISCHRG", 90.0, offset_sec=0),
        _observation("OL", 100.0, offset_sec=1),
        _observation("CAL DISCHRG", 90.0, offset_sec=2),
        _observation("OL", 100.0, offset_sec=3),
    ]
    telemetry_path = tmp_path / "telemetry.jsonl"
    telemetry_path.write_text("\n".join(json.dumps(_sample(item)) for item in fragments) + "\n")
    history_path = tmp_path / "history.jsonl"
    history_path.write_text(
        '{"kind":"blackout","at":"2026-08-23T00:00:00Z",'
        '"duration_s":1,"depth_pct":1.0,"efc":0.01}\n'
    )
    before = history_path.read_text()

    _Writer(tmp_path)

    assert history_path.read_text() == before


def test_startup_recovers_missing_known_outages_but_skips_unknown_origin(tmp_path: Path) -> None:
    writer = _Writer(tmp_path)
    writer.write(_observation("OB", 90, offset_sec=0), BlackoutKind.BLACKOUT_REAL)
    writer.write(_observation("OB", 89, offset_sec=1), BlackoutKind.BLACKOUT_REAL)
    writer.write(_observation("OL", 100, offset_sec=2), BlackoutKind.ONLINE)
    observations = [
        _observation("OB", 90, offset_sec=3),
        _observation("OB", 89, offset_sec=4),
        _observation("OL", 100, offset_sec=5),
        _observation("CAL", 90, offset_sec=6),
        _observation("CAL", 89, offset_sec=7),
        _observation("OL", 100, offset_sec=8),
        _observation("OB", 90, offset_sec=9),
        _observation("OB", 89, offset_sec=10),
        _observation("OL", 100, offset_sec=11),
    ]
    minimal_event_file.append_many(tmp_path / "telemetry.jsonl", map(_sample, observations))
    recovered = _Writer(tmp_path)
    rows = [json.loads(line) for line in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert [row["at"] for row in rows] == [
        "2026-08-22T00:00:00Z",
        "2026-08-22T00:00:03Z",
        "2026-08-22T00:00:09Z",
    ]
    recovered.storage.retry_reconciliation()
    _Writer(tmp_path)
    assert len((tmp_path / "history.jsonl").read_text().splitlines()) == 3


def test_ob_during_recharge_starts_a_distinct_episode(tmp_path: Path) -> None:
    writer = _Writer(tmp_path)
    assert writer.write(_observation("OB DISCHRG", 90.0), BlackoutKind.BLACKOUT_REAL)
    assert writer.write(_observation("OL", 99.0, offset_sec=1), BlackoutKind.ONLINE)
    assert writer.write(_observation("OL CHRG", 98.0, offset_sec=2), BlackoutKind.ONLINE)
    assert writer.write(_observation("OB DISCHRG", 97.0, offset_sec=3), BlackoutKind.BLACKOUT_REAL)
    assert writer.write(_observation("OL", 96.0, offset_sec=4), BlackoutKind.ONLINE)

    history = [json.loads(line) for line in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert [row["at"] for row in history] == [
        "2026-08-22T00:00:00Z",
        "2026-08-22T00:00:03Z",
    ]


def test_historical_fractional_timestamp_is_read_and_new_sample_is_whole_second(
    tmp_path: Path,
) -> None:
    path = tmp_path / "telemetry.jsonl"
    historical = {
        "at": "2026-08-22T00:00:00.123456Z",
        "battery_v": 13.3,
        "battery_pct": 40.0,
        "runtime_s": 600.0,
        "load_pct": 20.0,
        "input_v": 0.0,
        "output_v": 230.0,
        "status": "OB DISCHRG",
    }
    path.write_text(json.dumps(historical) + "\n")

    writer = _Writer(tmp_path)
    assert writer.write(_observation("OL", 100.0, offset_sec=1), BlackoutKind.ONLINE)

    rows = _lines(tmp_path)
    assert rows[0]["at"] == "2026-08-22T00:00:00.123456Z"
    assert rows[1]["at"] == "2026-08-22T00:00:01Z"


def test_append_handles_short_os_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "telemetry.jsonl"
    record = {
        "at": "2026-08-22T00:00:00Z",
        "battery_v": 13.3,
        "battery_pct": 40.0,
        "runtime_s": 600.0,
        "load_pct": 20.0,
        "input_v": 0.0,
        "output_v": 230.0,
        "status": "OB DISCHRG",
    }
    real_write = minimal_event_file.os.write
    calls = 0

    def short_write(fd: int, data: bytes) -> int:
        nonlocal calls
        calls += 1
        return real_write(fd, data[: max(1, len(data) // 2)])

    monkeypatch.setattr(minimal_event_file.os, "write", short_write)
    minimal_event_file.append(path, record)

    assert calls > 1
    assert minimal_event_file.read(path).records == (record,)


def test_writer_exposes_ir_observation_and_idempotent_model_receipt(tmp_path: Path) -> None:
    writer = TelemetryJsonlWriter(tmp_path)
    observation = {
        "event_at": "2026-08-22T00:00:00.900Z",
        "estimate": 0.023,
        "evidence_at": "2026-08-22T00:00:20.9Z",
        "uncertainty": 0.001,
        "reason": "stable load step",
    }
    assert writer.record_ir_observation(observation)
    assert not writer.record_ir_observation(observation)
    receipt = {
        "event_at": "2026-08-22T00:00:00Z",
        "evidence_at": "2026-08-22T00:00:20Z",
        "changes": {
            "physics.ir_compensation.k_volts_per_percent": {
                "from": 0.025,
                "to": 0.023,
                "delta": -0.002,
                "evidence_at": "2026-08-22T00:00:20Z",
                "reason": "cohort",
            }
        },
        "reason": "cohort",
    }
    assert writer.upsert_model_update(receipt)
    assert not writer.upsert_model_update(receipt)
    assert writer.ir_observations() == []
