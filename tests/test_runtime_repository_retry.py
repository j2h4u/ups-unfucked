"""A failed terminal sample must not merge the next episode into it."""

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.adapters import telemetry_jsonl
from src.adapters.battery_history import BatteryHistory
from src.adapters.minimal_event_file import read
from src.domain.values import BlackoutKind, PhysicalObservation
from src.runtime_repository import RuntimeRepository
from tests.repository_wait import wait_idle


@pytest.mark.parametrize("failure", ["raw", "summary"])
def test_terminal_write_retry_keeps_following_episode_separate(tmp_path, monkeypatch, failure):
    monkeypatch.setattr("src.runtime_repository._RETRY_SECONDS", 0.01)
    original = BatteryHistory.episode
    failed = False
    recovered = threading.Event()
    summaries = 0

    def fail_once(history, records, *, physical_kind=None):
        nonlocal failed, summaries
        if not failed:
            failed = True
            raise OSError("temporary failure")
        original(history, records, physical_kind=physical_kind)
        summaries += 1
        if summaries == 2:
            recovered.set()

    if failure == "summary":
        monkeypatch.setattr(BatteryHistory, "episode", fail_once)
    else:
        original_append = telemetry_jsonl.append_many

        def fail_terminal(path, rows):
            nonlocal failed
            if rows and rows[-1]["status"] == "OL" and not failed:
                failed = True
                raise OSError("temporary raw failure")
            original_append(path, rows)

        monkeypatch.setattr(telemetry_jsonl, "append_many", fail_terminal)
    model = SimpleNamespace(
        close=lambda: None, last_feedback=lambda: None, current_snapshot=lambda: None
    )
    repository = RuntimeRepository(
        SimpleNamespace(model_dir=tmp_path, ema_window_sec=30),
        model,
        on_error=lambda error: None,
        clear_error=lambda: None,
        restore_recharge=lambda start, last: None,
    )
    repository.start()
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for index, (status, kind) in enumerate(
        (
            ("OB", BlackoutKind.BLACKOUT_REAL),
            ("OL", BlackoutKind.ONLINE),
            ("CAL", BlackoutKind.BLACKOUT_TEST),
            ("OL", BlackoutKind.ONLINE),
        )
    ):
        observation = PhysicalObservation(
            monotonic_ns=index * 1_000_000_000,
            wall_time_utc=start + timedelta(seconds=index),
            raw_status=status,
            battery_voltage_v=13.0,
            load_percent=20.0,
            input_voltage_v=0.0 if status != "OL" else 230.0,
            battery_pct=100.0,
            runtime_s=1000.0,
            output_v=230.0,
        )
        repository.observe(observation, kind, index, True)
    if failure == "summary":
        assert recovered.wait(5)
    assert wait_idle(repository, 5)
    repository.stop()
    rows = read(tmp_path / "telemetry.jsonl").records
    assert [row["status"] for row in rows] == ["OB", "OL", "CAL", "OL"]
    history = [json.loads(line) for line in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert [row["kind"] for row in history] == ["blackout", "self_test"]
    assert failed


def test_summary_failure_does_not_block_later_raw_samples(tmp_path, monkeypatch):
    monkeypatch.setattr("src.runtime_repository._RETRY_SECONDS", 0.05)
    allow = threading.Event()
    original = BatteryHistory.episode

    def delayed(history, records, *, physical_kind=None):
        if not allow.is_set():
            raise OSError("history unavailable")
        original(history, records, physical_kind=physical_kind)

    monkeypatch.setattr(BatteryHistory, "episode", delayed)
    model = SimpleNamespace(
        close=lambda: None, last_feedback=lambda: None, current_snapshot=lambda: None
    )
    repository = RuntimeRepository(
        SimpleNamespace(model_dir=tmp_path, ema_window_sec=30),
        model,
        on_error=lambda error: None,
        clear_error=lambda: None,
        restore_recharge=lambda start, last: None,
    )
    repository.start()
    start = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for index, status in enumerate(("OB", "OL", "OB", "OL")):
        observation = PhysicalObservation(
            monotonic_ns=index * 1_000_000_000,
            wall_time_utc=start + timedelta(seconds=index),
            raw_status=status,
            battery_voltage_v=13.0,
            load_percent=20.0,
            input_voltage_v=0.0 if status == "OB" else 230.0,
            battery_pct=100.0,
            runtime_s=1000.0,
            output_v=230.0,
        )
        kind = BlackoutKind.BLACKOUT_REAL if status == "OB" else BlackoutKind.ONLINE
        repository.observe(observation, kind, index, True)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        path = tmp_path / "telemetry.jsonl"
        if path.exists() and len(read(path).records) == 4:
            break
        time.sleep(0.01)
    assert [row["status"] for row in read(path).records] == ["OB", "OL", "OB", "OL"]
    assert not repository.learning_allowed
    allow.set()
    assert wait_idle(repository, 5)
    repository.stop()
    history = [json.loads(line) for line in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert [row["kind"] for row in history] == ["blackout", "blackout"]
