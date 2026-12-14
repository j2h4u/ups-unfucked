import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import src.adapters.minimal_event_file as minimal_event_file
import src.adapters.telemetry_jsonl as telemetry_jsonl
from src.adapters.telemetry_jsonl import TelemetryJsonlWriter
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


def test_writer_records_blackout_recharge_and_one_terminal_sample(tmp_path: Path) -> None:
    writer = TelemetryJsonlWriter(tmp_path)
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
    assert completed[-1]["status"] == "OL CHRG"
    assert writer.take_completed_episode() is None


def test_full_online_start_is_silent_but_recharge_restart_is_recorded(tmp_path: Path) -> None:
    writer = TelemetryJsonlWriter(tmp_path)
    assert not writer.write(_observation("OL", 100.0), BlackoutKind.ONLINE)
    assert not writer.write(_observation("OL CHRG", 99.0), BlackoutKind.ONLINE)
    assert not writer.write(_observation("OL", 100.0), BlackoutKind.ONLINE)
    assert not (tmp_path / "telemetry.jsonl").exists()


def test_silent_online_samples_are_time_bounded_and_flush_before_event(tmp_path: Path) -> None:
    writer = TelemetryJsonlWriter(tmp_path, silent_window_sec=3)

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
    writer = TelemetryJsonlWriter(tmp_path, silent_window_sec=120)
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
    writer = TelemetryJsonlWriter(tmp_path, silent_window_sec=120)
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
    writer = TelemetryJsonlWriter(tmp_path, silent_window_sec=120)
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
    writer = TelemetryJsonlWriter(tmp_path, silent_window_sec=3)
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
    writer = TelemetryJsonlWriter(tmp_path, silent_window_sec=3)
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
    writer = TelemetryJsonlWriter(tmp_path, silent_window_sec=3)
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
    writer = TelemetryJsonlWriter(tmp_path, silent_window_sec=120)
    for offset_sec in range(4):
        assert not writer.write(
            _observation("OL", 100.0, offset_sec=offset_sec), BlackoutKind.ONLINE
        )

    assert not (tmp_path / "telemetry.jsonl").exists()


def test_pre_event_batch_uses_one_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import time

    writer = TelemetryJsonlWriter(tmp_path, silent_window_sec=120)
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


def test_summary_failure_retries_without_duplicate_raw_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = TelemetryJsonlWriter(tmp_path)
    writer.write(_observation("OB", 90.0), BlackoutKind.BLACKOUT_REAL)
    real_episode = writer._history.episode
    monkeypatch.setattr(
        writer._history, "episode", lambda *a, **k: (_ for _ in ()).throw(OSError())
    )
    writer.write(_observation("OL", 100.0, offset_sec=1), BlackoutKind.ONLINE)
    assert writer.take_completed_episode() is None
    monkeypatch.setattr(writer._history, "episode", real_episode)
    writer._retry_after = 0
    writer.write(_observation("OL", 100.0, offset_sec=2), BlackoutKind.ONLINE)
    assert writer.take_completed_episode() is not None
    assert len(_lines(tmp_path)) == 2


def test_pending_summary_retries_on_schedule_without_blocking_samples(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [100.0]
    monkeypatch.setattr(telemetry_jsonl, "time", SimpleNamespace(monotonic=lambda: now[0]))
    writer = TelemetryJsonlWriter(tmp_path)
    original = writer._history.episode
    calls = []

    def fail(*args, **kwargs):
        calls.append(1)
        raise OSError("temporary")

    monkeypatch.setattr(writer._history, "episode", fail)
    writer.write(_observation("OB", 90.0), BlackoutKind.BLACKOUT_REAL)
    writer.write(_observation("OL", 99.0, offset_sec=1), BlackoutKind.ONLINE)
    for offset in range(2, 8):
        writer.write(_observation("OL CHRG", 99.0, offset_sec=offset), BlackoutKind.ONLINE)
    assert len(calls) == 1
    assert len(_lines(tmp_path)) == 8
    monkeypatch.setattr(writer._history, "episode", original)
    now[0] += 31
    writer.write(_observation("OL", 100.0, offset_sec=8), BlackoutKind.ONLINE)
    assert writer.take_completed_episode() is not None
    assert writer.take_completed_episode() is None


def test_repaired_unreadable_telemetry_restores_active_episode_on_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [100.0]
    monkeypatch.setattr(telemetry_jsonl, "time", SimpleNamespace(monotonic=lambda: now[0]))
    path = tmp_path / "telemetry.jsonl"
    path.write_bytes(b"invalid\n")
    writer = TelemetryJsonlWriter(tmp_path)
    path.write_bytes(minimal_event_file.encode(telemetry_jsonl._sample(_observation("OB", 90.0))))
    now[0] += 31
    writer.write(_observation("OL", 100.0, offset_sec=1), BlackoutKind.ONLINE)
    assert writer.take_completed_episode() is not None
    assert len(_lines(tmp_path)) == 2


def test_torn_tail_is_preserved_and_not_joined_to_new_sample(tmp_path: Path) -> None:
    path = tmp_path / "telemetry.jsonl"
    path.write_bytes(b'{"at":')
    writer = TelemetryJsonlWriter(tmp_path)
    writer.write(_observation("OB", 90.0), BlackoutKind.BLACKOUT_REAL)
    assert len(_lines(tmp_path)) == 1
    assert next(tmp_path.glob("telemetry-torn-*.bin")).read_bytes() == b'{"at":'


def test_batch_sync_failure_rolls_back_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    writer = TelemetryJsonlWriter(tmp_path, silent_window_sec=120)
    writer.write(_observation("OL", 100.0), BlackoutKind.ONLINE)
    real_fsync = os.fsync
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("sync failed")))
    with pytest.raises(OSError, match="sync failed"):
        writer.write(_observation("OB", 90.0, offset_sec=1), BlackoutKind.BLACKOUT_REAL)
    monkeypatch.setattr(os, "fsync", real_fsync)
    writer.write(_observation("OB", 90.0, offset_sec=1), BlackoutKind.BLACKOUT_REAL)
    assert len(_lines(tmp_path)) == 2


def test_failed_pre_event_flush_preserves_unwritten_samples_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writer = TelemetryJsonlWriter(tmp_path, silent_window_sec=120)
    for offset_sec in range(2):
        assert not writer.write(
            _observation("OL", 100.0, offset_sec=offset_sec), BlackoutKind.ONLINE
        )

    real_append = telemetry_jsonl.append_many

    def append_fail(path: Path, records: object) -> None:
        raise OSError("full disk")

    monkeypatch.setattr(telemetry_jsonl, "append_many", append_fail)
    event = _observation("OB DISCHRG", 90.0, offset_sec=2)
    with pytest.raises(OSError, match="full disk"):
        writer.write(event, BlackoutKind.BLACKOUT_REAL)

    monkeypatch.setattr(telemetry_jsonl, "append_many", real_append)
    assert writer.write(event, BlackoutKind.BLACKOUT_REAL)
    assert [row["at"] for row in _lines(tmp_path)] == [
        "2026-08-22T00:00:00Z",
        "2026-08-22T00:00:01Z",
        "2026-08-22T00:00:02Z",
    ]


def test_rebooted_writer_closes_old_ob_tail_on_full_online_observation(tmp_path: Path) -> None:
    first = TelemetryJsonlWriter(tmp_path)
    assert first.write(_observation("OB DISCHRG", 40.0), BlackoutKind.BLACKOUT_REAL)

    rebooted = TelemetryJsonlWriter(tmp_path)
    assert rebooted.write(_observation("OL", 100.0, offset_sec=1), BlackoutKind.ONLINE)

    rows = _lines(tmp_path)
    assert [row["status"] for row in rows] == ["OB DISCHRG", "OL"]
    completed = rebooted.take_completed_episode()
    assert completed is not None
    assert [row["status"] for row in completed] == ["OB DISCHRG", "OL"]
    assert rebooted.take_completed_episode() is None


def test_rebooted_writer_continues_ob_tail_without_duplicate_lines(tmp_path: Path) -> None:
    first = TelemetryJsonlWriter(tmp_path)
    assert first.write(_observation("OB DISCHRG", 40.0), BlackoutKind.BLACKOUT_REAL)

    rebooted = TelemetryJsonlWriter(tmp_path)
    assert rebooted.write(
        _observation("OB DISCHRG", 39.0, offset_sec=1), BlackoutKind.BLACKOUT_REAL
    )
    assert rebooted.write(_observation("OL", 100.0, offset_sec=2), BlackoutKind.ONLINE)

    rows = _lines(tmp_path)
    assert [row["status"] for row in rows] == ["OB DISCHRG", "OB DISCHRG", "OL"]
    assert len(rows) == 3


def test_restart_after_terminal_below_full_ol_does_not_resume_recharge(tmp_path: Path) -> None:
    writer = TelemetryJsonlWriter(tmp_path)
    assert writer.write(_observation("OB DISCHRG", 90.0), BlackoutKind.BLACKOUT_REAL)
    assert writer.write(_observation("OL", 99.0, offset_sec=1), BlackoutKind.ONLINE)
    before = _lines(tmp_path)

    rebooted = TelemetryJsonlWriter(tmp_path)
    assert not rebooted.write(_observation("OL", 98.0, offset_sec=2), BlackoutKind.ONLINE)
    assert _lines(tmp_path) == before


def test_restart_resumes_explicit_incomplete_recharge(tmp_path: Path) -> None:
    writer = TelemetryJsonlWriter(tmp_path)
    assert writer.write(_observation("OB DISCHRG", 90.0), BlackoutKind.BLACKOUT_REAL)
    assert writer.write(_observation("OL CHRG", 30.0, offset_sec=1), BlackoutKind.ONLINE)

    rebooted = TelemetryJsonlWriter(tmp_path)
    recharge_start = rebooted.recharge_start()
    assert recharge_start is not None
    assert recharge_start.battery_pct == 30.0
    assert rebooted.write(_observation("OL CHRG", 31.0, offset_sec=2), BlackoutKind.ONLINE)

    assert [row["battery_pct"] for row in _lines(tmp_path)] == [90.0, 30.0, 31.0]


def test_restart_recharge_start_does_not_cross_observation_gap(tmp_path: Path) -> None:
    rows = [_observation("OL CHRG", 30, offset_sec=1), _observation("OL CHRG", 31, offset_sec=5)]
    minimal_event_file.append_many(tmp_path / "telemetry.jsonl", map(telemetry_jsonl._sample, rows))
    start = TelemetryJsonlWriter(tmp_path).recharge_start()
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
    telemetry_path.write_text(
        "\n".join(json.dumps(telemetry_jsonl._sample(item)) for item in fragments) + "\n"
    )
    history_path = tmp_path / "history.jsonl"
    history_path.write_text(
        '{"kind":"blackout","at":"2026-08-23T00:00:00Z",'
        '"duration_s":1,"depth_pct":1.0,"efc":0.01}\n'
    )
    before = history_path.read_text()

    TelemetryJsonlWriter(tmp_path)

    assert history_path.read_text() == before


def test_startup_recovers_missing_known_outages_but_skips_unknown_origin(tmp_path: Path) -> None:
    writer = TelemetryJsonlWriter(tmp_path)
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
    minimal_event_file.append_many(
        tmp_path / "telemetry.jsonl", map(telemetry_jsonl._sample, observations)
    )
    recovered = TelemetryJsonlWriter(tmp_path)
    rows = [json.loads(line) for line in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert [row["at"] for row in rows] == [
        "2026-08-22T00:00:00Z",
        "2026-08-22T00:00:03Z",
        "2026-08-22T00:00:09Z",
    ]
    assert recovered.take_completed_episode() is not None
    assert recovered.take_completed_episode() is not None
    assert recovered.take_completed_episode() is None
    assert TelemetryJsonlWriter(tmp_path).take_completed_episode() is None


def test_ob_during_recharge_starts_a_distinct_episode(tmp_path: Path) -> None:
    writer = TelemetryJsonlWriter(tmp_path)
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

    writer = TelemetryJsonlWriter(tmp_path)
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
