import json
import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

import src.adapters.telemetry_jsonl as telemetry_jsonl
import src.monitor as monitor
from src.adapters.minimal_event_file import sample
from src.adapters.telemetry_jsonl import TelemetryJsonlWriter
from src.application.safety import SafetyPublication
from src.battery_math.lut import LutPoint
from src.domain.model_feedback import IRObservation, ModelFeedbackProposal
from src.domain.values import BlackoutKind, FrozenModelSnapshot, PhysicalObservation
from src.monitor import MonitorDaemon, RuntimeDependencies
from src.monitor_config import Config


class _Telemetry:
    def __init__(self, observations: tuple[PhysicalObservation, ...]) -> None:
        self._observations = iter(observations)

    def read(self) -> PhysicalObservation:
        return next(self._observations)


class _Model:
    def __init__(self) -> None:
        self.ir_k = 0.015
        self.apply_calls: list[dict[str, object]] = []
        self.receipt: dict[str, object] | None = None

    def current_snapshot(self) -> FrozenModelSnapshot:
        return FrozenModelSnapshot(
            7.2,
            12.0,
            510.0,
            1.2,
            self.ir_k,
            0.0,
            (LutPoint(13.7, 1.0), LutPoint(10.8, 0.0)),
        )

    def close(self) -> None:
        return None

    def last_feedback(self) -> dict[str, object] | None:
        return self.receipt

    def apply_feedback(
        self,
        *,
        ir_k: float | None = None,
        event_receipt: dict[str, object] | None = None,
    ) -> dict[str, tuple[float, float]]:
        self.apply_calls.append({"ir_k": ir_k, "event_receipt": event_receipt})
        if event_receipt is not None and self.receipt is not None:
            if event_receipt["event_at"] == self.receipt["event_at"]:
                return {}
        changes: dict[str, tuple[float, float]] = {}
        if ir_k is not None and ir_k != self.ir_k:
            before = self.ir_k
            self.ir_k = ir_k
            changes["physics.ir_compensation.k_volts_per_percent"] = (before, self.ir_k)
        if changes and event_receipt is not None:
            self.receipt = {
                "event_at": event_receipt["event_at"],
                "evidence_at": event_receipt["evidence_at"],
                "changes": {
                    field: {
                        "from": before,
                        "to": after,
                        "delta": after - before,
                        **event_receipt["field_metadata"][field],  # type: ignore[index]
                    }
                    for field, (before, after) in changes.items()
                },
                "reason": event_receipt["reason"],
            }
        return changes


class _Publisher:
    def __init__(self) -> None:
        self.publications: list[SafetyPublication] = []
        self.channels: list[tuple[str, BaseException | str]] = []

    def stage(self, _context: object) -> None:
        return None

    def publish(self, publication: SafetyPublication) -> None:
        self.publications.append(publication)

    def record_channel_error(self, channel: str, error: BaseException | str) -> None:
        self.channels.append((channel, error))

    def clear_channel_error(self, channel: str) -> None:
        if channel not in {"poll", "storage"}:
            raise ValueError(f"unknown error channel: {channel}")

    def invalidate_output(self) -> None:
        return None

    def handle_poll_failure(
        self, _error: BaseException, *, now: float | None = None, invalidate_reserve: bool = False
    ) -> object:
        del now, invalidate_reserve
        return None

    @property
    def watchdog_healthy(self) -> bool:
        return True


def _observation(
    status: str,
    battery_pct: float,
    *,
    monotonic_ns: int = 1,
    wall_offset_sec: int = 0,
) -> PhysicalObservation:
    return PhysicalObservation(
        monotonic_ns,
        datetime(2026, 8, 22, tzinfo=timezone.utc) + timedelta(seconds=wall_offset_sec),
        status,
        13.3,
        20.0,
        0.0 if status.startswith("OB") else 230.0,
        battery_pct=battery_pct,
        runtime_s=600.0,
        output_v=230.0,
    )


def _daemon(
    tmp_path: Path,
    observations: tuple[PhysicalObservation, ...],
    writer: Any,
    model: _Model | None = None,
):
    return MonitorDaemon(
        Config(model_dir=tmp_path),
        RuntimeDependencies(
            telemetry=_Telemetry(observations),
            model=model or _Model(),
            publisher=_Publisher(),
            telemetry_writer=writer,
        ),
    )


def test_safety_publication_is_followed_by_minimal_telemetry(tmp_path: Path) -> None:
    blackout = _observation("OB DISCHRG", 40.0)
    charging = _observation("OL CHRG", 80.0)
    full = _observation("OL", 100.0)
    writer = TelemetryJsonlWriter(tmp_path)
    daemon = _daemon(tmp_path, (blackout, blackout, charging, full, full), writer)

    for _ in range(5):
        daemon.poll_once()

    rows = [json.loads(line) for line in (tmp_path / "telemetry.jsonl").read_text().splitlines()]
    assert len(rows) == 4
    assert len(rows[0]) == 8


def test_poll_recovery_is_logged_once_after_repeated_failures(tmp_path: Path, caplog) -> None:
    caplog.set_level(logging.INFO)
    observation = _observation("OL", 100.0)
    daemon = _daemon(tmp_path, (), TelemetryJsonlWriter(tmp_path))
    daemon._telemetry.read = Mock(
        side_effect=[
            observation,
            OSError("offline"),
            replace(observation, battery_voltage_v=None),
            observation,
            observation,
        ]
    )

    assert [daemon._run_poll_iteration() for _ in range(5)] == [
        (True, True),
        (True, False),
        (True, False),
        (True, True),
        (True, True),
    ]
    messages = [record.message for record in caplog.records]
    assert messages.count("Safety poll ready") == 1
    assert sum(message.startswith("Safety poll unavailable:") for message in messages) == 2
    assert messages.count("Safety poll recovered") == 1
    assert messages.index("Safety poll recovered") > max(
        index
        for index, message in enumerate(messages)
        if message.startswith("Safety poll unavailable:")
    )


def test_first_poll_failure_logs_recovery_without_ready(tmp_path: Path, caplog) -> None:
    caplog.set_level(logging.INFO)
    observation = _observation("OL", 100.0)
    daemon = _daemon(tmp_path, (), TelemetryJsonlWriter(tmp_path))
    daemon._telemetry.read = Mock(side_effect=[OSError("offline"), observation, observation])

    assert [daemon._run_poll_iteration() for _ in range(3)] == [
        (True, False),
        (True, True),
        (True, True),
    ]
    messages = [record.message for record in caplog.records]
    assert "Safety poll ready" not in messages
    assert messages.count("Safety poll recovered") == 1


def test_one_closed_natural_blackout_only_persists_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = datetime(2026, 8, 22, tzinfo=timezone.utc)
    observations = []
    for index in range(12):
        high_load = index >= 6
        observations.append(
            PhysicalObservation(
                index * 1_000_000_000,
                start + timedelta(seconds=index),
                "OB DISCHRG",
                12.6 - 0.001 * index - (0.3 if high_load else 0.0),
                40.0 if high_load else 20.0,
                0.0,
                battery_pct=90.0,
                runtime_s=600.0,
                output_v=230.0,
            )
        )
    observations.append(
        PhysicalObservation(
            12_000_000_000,
            start + timedelta(seconds=12),
            "OL CHRG",
            12.3,
            40.0,
            230.0,
            battery_pct=90.0,
            runtime_s=600.0,
            output_v=230.0,
        )
    )
    observations.append(
        PhysicalObservation(
            13_000_000_000,
            start + timedelta(seconds=13),
            "OL",
            13.3,
            40.0,
            230.0,
            battery_pct=100.0,
            runtime_s=1800.0,
            output_v=230.0,
        )
    )
    model = _Model()
    monkeypatch.setattr(
        monitor,
        "extract_ir_observation",
        lambda _rows, *, event_at: IRObservation(event_at, 0.023, event_at, 0.001, "IR"),
    )
    daemon = _daemon(tmp_path, tuple(observations), TelemetryJsonlWriter(tmp_path), model)

    for _ in observations:
        daemon.poll_once()

    assert model.ir_k == pytest.approx(0.015)
    history = [json.loads(line) for line in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert [row["kind"] for row in history].count("ir_observation") == 1
    assert model.ir_k == pytest.approx(0.015)
    assert model.apply_calls == []


def _closed_episode() -> tuple[dict[str, object], ...]:
    return (
        sample("2026-08-22T00:00:00Z", 12.6, 90.0, 600.0, 20.0, 0.0, 230.0, "OB DISCHRG"),
        sample("2026-08-22T00:00:01Z", 12.3, 90.0, 599.0, 20.0, 230.0, 230.0, "OL CHRG"),
    )


def test_attempt_after_restart_requires_online_evidence_before_learning() -> None:
    attempts = ("2026-08-22T00:00:00Z",)
    event = "2026-08-22T00:01:00Z"
    assert monitor.ambiguous_attempt(event, attempts, (), 12)
    assert not monitor.ambiguous_attempt(
        event, attempts, ({"at": "2026-08-22T00:00:30Z", "status": "OL"},), 12
    )
    assert monitor.ambiguous_attempt(
        "2026-08-22T00:00:10Z",
        attempts,
        ({"at": "2026-08-22T00:00:05Z", "status": "OL"},),
        12,
    )


def test_failed_feedback_replays_durable_episode_on_next_poll(tmp_path: Path, monkeypatch) -> None:
    daemon = _daemon(tmp_path, (), TelemetryJsonlWriter(tmp_path), _Model())
    daemon._feedback_replayed = True
    calls = []

    def apply(episodes, *_records):
        calls.append(episodes)
        if len(calls) == 1:
            raise OSError("temporary feedback failure")

    monkeypatch.setattr(daemon, "_apply_feedback", apply)
    daemon._run_model_feedback(_closed_episode())
    assert not daemon._feedback_replayed
    daemon._feedback_retry_after = 0
    daemon._run_model_feedback(None)
    assert daemon._feedback_replayed
    assert len(calls) == 2


def test_corrupt_history_is_not_rescanned_each_poll_and_recovers(tmp_path, monkeypatch) -> None:
    from src.adapters.minimal_event_file import append_many

    append_many(tmp_path / "telemetry.jsonl", _closed_episode())
    history = tmp_path / "history.jsonl"
    history.write_text("broken\n")
    now = [100.0]
    clock = SimpleNamespace(monotonic=lambda: now[0])
    monkeypatch.setattr(monitor, "time", clock)
    monkeypatch.setattr(telemetry_jsonl, "time", clock)
    reads = {"telemetry.jsonl": 0, "history.jsonl": 0}
    read_bytes, read_text = Path.read_bytes, Path.read_text

    def counted_bytes(path):
        if path.name in reads:
            reads[path.name] += 1
        return read_bytes(path)

    def counted_text(path, *args, **kwargs):
        if path.name in reads:
            reads[path.name] += 1
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_bytes", counted_bytes)
    monkeypatch.setattr(Path, "read_text", counted_text)
    writer = TelemetryJsonlWriter(tmp_path)
    daemon = _daemon(tmp_path, (), writer, _Model())
    daemon._run_model_feedback(None)
    assert reads["telemetry.jsonl"] == 1
    initial = reads.copy()
    for offset in range(10):
        writer.write(_observation("OL", 100, wall_offset_sec=offset + 2), BlackoutKind.ONLINE)
        daemon._run_model_feedback(None)
    assert reads == initial
    history.write_text("")
    now[0] += 31
    writer.write(_observation("OL", 100, wall_offset_sec=12), BlackoutKind.ONLINE)
    daemon._run_model_feedback(writer.take_completed_episode())
    assert daemon._feedback_replayed
    assert (
        len(
            [
                row
                for row in history.read_text().splitlines()
                if json.loads(row)["kind"] == "blackout"
            ]
        )
        == 1
    )


def test_three_consistent_observations_use_one_atomic_feedback_write(
    tmp_path: Path, monkeypatch
) -> None:
    model = _Model()
    writer = TelemetryJsonlWriter(tmp_path)
    daemon = _daemon(tmp_path, (), writer, model)
    monkeypatch.setattr(
        monitor,
        "extract_ir_observation",
        lambda _rows, *, event_at: IRObservation(event_at, 0.023, event_at, 0.001, "IR"),
    )
    monkeypatch.setattr(
        monitor,
        "propose_ir_cohort_feedback",
        lambda saved, _new, _snapshot: (
            ModelFeedbackProposal(0.023, "IR cohort", saved[-1]["evidence_at"])
            if len(saved) >= 3
            else None
        ),
    )

    for index in range(3):
        episode = (
            sample(
                f"2026-08-22T00:00:0{index}Z", 12.6, 90.0, 600.0, 20.0, 0.0, 230.0, "OB DISCHRG"
            ),
            sample(f"2026-08-22T00:00:1{index}Z", 12.3, 90.0, 599.0, 20.0, 230.0, 230.0, "OL CHRG"),
        )
        daemon._apply_feedback((episode,))

    assert model.apply_calls[0]["ir_k"] == pytest.approx(0.023)
    assert len(model.apply_calls) == 1
    history = [json.loads(line) for line in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert [row["kind"] for row in history].count("ir_observation") == 3
    assert [row["kind"] for row in history].count("model_update") == 1


def test_conflicting_observations_write_no_model_or_audit(tmp_path: Path, monkeypatch) -> None:
    model = _Model()
    writer = TelemetryJsonlWriter(tmp_path)
    daemon = _daemon(tmp_path, (), writer, model)
    monkeypatch.setattr(
        monitor,
        "extract_ir_observation",
        lambda _rows, *, event_at: IRObservation(event_at, 0.023, event_at, 0.001, "IR"),
    )
    monkeypatch.setattr(monitor, "propose_ir_cohort_feedback", lambda *_args: None)

    daemon._apply_feedback((_closed_episode(),))

    assert model.apply_calls == []
    assert (tmp_path / "history.jsonl").exists()
    assert "ir_observation" in (tmp_path / "history.jsonl").read_text()


def test_telemetry_storage_error_is_health_only(tmp_path: Path) -> None:
    class FailingWriter:
        def write(self, _observation: PhysicalObservation, _kind: BlackoutKind) -> bool:
            raise OSError("read-only events directory")

    publisher = _Publisher()
    daemon = MonitorDaemon(
        Config(model_dir=tmp_path),
        RuntimeDependencies(
            telemetry=_Telemetry((_observation("OB DISCHRG", 40.0),)),
            model=_Model(),
            publisher=publisher,
            telemetry_writer=FailingWriter(),  # type: ignore[arg-type]
        ),
    )

    result = daemon.poll_once()

    assert result.publication is publisher.publications[0]
    assert publisher.channels and publisher.channels[0][0] == "storage"


def _write_event(tmp_path: Path, status: str, at: str) -> None:
    event_path = tmp_path / "telemetry.jsonl"
    event_path.write_text(
        json.dumps(sample(at, 13.3, 80.0, 600.0, 20.0, 230.0, 230.0, status)) + "\n"
    )


def _command_config(tmp_path: Path) -> Path:
    path = tmp_path / "upsmon.conf"
    path.write_text("MONITOR cyberpower-virtual@localhost 1 test-user [REDACTED_SECRET] primary\n")
    return path


def test_quick_self_test_waits_for_ema_horizon_then_runs_once(tmp_path: Path, monkeypatch) -> None:
    command_config = _command_config(tmp_path)
    monkeypatch.setattr(monitor, "NUT_COMMAND_CONFIG_PATH", command_config)
    command = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(monitor.subprocess, "run", command)
    daemon = _daemon(
        tmp_path,
        (
            _observation("OL", 100.0, monotonic_ns=1_000_000_000),
            _observation("OL", 100.0, monotonic_ns=60_000_000_000),
            _observation("OL", 100.0, monotonic_ns=121_000_000_000),
            _observation("OL", 100.0, monotonic_ns=122_000_000_000),
        ),
        TelemetryJsonlWriter(tmp_path),
    )

    daemon.poll_once()
    daemon.poll_once()
    command.assert_not_called()
    daemon.poll_once()
    daemon.poll_once()

    command.assert_called_once()
    assert command.call_args.args[0][-2:] == ["cyberpower@localhost", "test.battery.start.quick"]


@pytest.mark.parametrize("status", ["OB DISCHRG", "CAL"])
def test_quick_self_test_respects_recent_natural_blackout_and_self_test(
    tmp_path: Path, monkeypatch, status: str
) -> None:
    command_config = _command_config(tmp_path)
    monkeypatch.setattr(monitor, "NUT_COMMAND_CONFIG_PATH", command_config)
    command = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(monitor.subprocess, "run", command)
    _write_event(tmp_path, status, "2026-08-21T00:00:00Z")
    daemon = _daemon(
        tmp_path,
        (
            _observation("OL", 100.0, monotonic_ns=1_000_000_000),
            _observation("OL", 100.0, monotonic_ns=121_000_000_000),
        ),
        TelemetryJsonlWriter(tmp_path),
    )

    daemon.poll_once()
    daemon.poll_once()

    command.assert_not_called()


@pytest.mark.parametrize("status, battery_pct", [("OL", 99.0), ("OB DISCHRG", 100.0)])
def test_quick_self_test_requires_full_online_ups(
    tmp_path: Path, monkeypatch, status: str, battery_pct: float
) -> None:
    command_config = _command_config(tmp_path)
    monkeypatch.setattr(monitor, "NUT_COMMAND_CONFIG_PATH", command_config)
    command = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(monitor.subprocess, "run", command)
    daemon = _daemon(
        tmp_path,
        (
            _observation("OL", 100.0, monotonic_ns=1_000_000_000),
            _observation(status, battery_pct, monotonic_ns=121_000_000_000),
        ),
        TelemetryJsonlWriter(tmp_path),
    )

    daemon.poll_once()
    daemon.poll_once()

    command.assert_not_called()


def test_quick_self_test_skips_malformed_telemetry_without_affecting_publication(
    tmp_path: Path, monkeypatch
) -> None:
    command_config = _command_config(tmp_path)
    monkeypatch.setattr(monitor, "NUT_COMMAND_CONFIG_PATH", command_config)
    command = Mock(return_value=Mock(returncode=0))
    monkeypatch.setattr(monitor.subprocess, "run", command)
    event_path = tmp_path / "telemetry.jsonl"
    event_path.write_text("not-json\n")
    daemon = _daemon(
        tmp_path,
        (
            _observation("OL", 100.0, monotonic_ns=1_000_000_000),
            _observation("OL", 100.0, monotonic_ns=121_000_000_000),
        ),
        TelemetryJsonlWriter(tmp_path),
    )

    result = daemon.poll_once()
    result = daemon.poll_once()

    command.assert_not_called()
    assert result.publication


def test_quick_self_test_failure_is_health_only_and_not_retried_same_day(
    tmp_path: Path, monkeypatch
) -> None:
    command_config = _command_config(tmp_path)
    monkeypatch.setattr(monitor, "NUT_COMMAND_CONFIG_PATH", command_config)
    command = Mock(return_value=Mock(returncode=1))
    monkeypatch.setattr(monitor.subprocess, "run", command)
    daemon = _daemon(
        tmp_path,
        (
            _observation("OL", 100.0, monotonic_ns=1_000_000_000),
            _observation("OL", 100.0, monotonic_ns=121_000_000_000),
        ),
        TelemetryJsonlWriter(tmp_path),
    )

    first = daemon.poll_once()
    second = daemon.poll_once()

    command.assert_called_once()
    assert first.publication and second.publication


def test_failed_quick_test_cannot_attribute_following_cal_as_self_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(monitor, "_run_quick_self_test", Mock(side_effect=RuntimeError("failed")))
    observations = (
        _observation("OL", 100.0, monotonic_ns=1_000_000_000),
        _observation("OL", 100.0, monotonic_ns=121_000_000_000),
        _observation("CAL DISCHRG", 99.0, monotonic_ns=122_000_000_000),
    )
    daemon = _daemon(tmp_path, observations, TelemetryJsonlWriter(tmp_path))

    daemon.poll_once()
    daemon.poll_once()
    result = daemon.poll_once()

    assert result.calculation.event_class == BlackoutKind.BLACKOUT_REAL


def test_expired_success_marker_cannot_attribute_following_cal_as_self_test(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(monitor, "_run_quick_self_test", Mock())
    daemon = _daemon(
        tmp_path,
        (
            _observation("OL", 100.0, monotonic_ns=1_000_000_000),
            _observation("OL", 100.0, monotonic_ns=121_000_000_000),
            _observation("CAL DISCHRG", 99.0, monotonic_ns=122_000_000_000),
        ),
        TelemetryJsonlWriter(tmp_path),
    )

    daemon.poll_once()
    daemon.poll_once()
    daemon._pending_self_test_until = daemon._monotonic_clock() - 1.0
    result = daemon.poll_once()

    assert result.calculation.event_class == BlackoutKind.BLACKOUT_REAL


def test_successful_command_is_not_provenance_across_daemon_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(monitor, "_run_quick_self_test", Mock())
    first = _daemon(
        tmp_path,
        (
            _observation("OL", 100.0, monotonic_ns=1_000_000_000),
            _observation("OL", 100.0, monotonic_ns=121_000_000_000),
        ),
        TelemetryJsonlWriter(tmp_path),
    )
    first.poll_once()
    first.poll_once()

    second = _daemon(
        tmp_path,
        (
            _observation("CAL DISCHRG", 99.0),
            _observation("OL", 100.0, monotonic_ns=2),
        ),
        TelemetryJsonlWriter(tmp_path),
    )
    result = second.poll_once()
    second.poll_once()

    assert result.calculation.event_class == BlackoutKind.BLACKOUT_REAL
    history = [json.loads(line) for line in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert [row["kind"] for row in history] == ["self_test_attempt", "blackout"]


def test_successful_quick_test_attributes_one_mixed_battery_episode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command = Mock()
    monkeypatch.setattr(monitor, "_run_quick_self_test", command)
    observations = (
        _observation("OL", 100.0, monotonic_ns=1_000_000_000),
        _observation("OL", 100.0, monotonic_ns=121_000_000_000),
        _observation("CAL DISCHRG", 99.0, monotonic_ns=122_000_000_000),
        _observation("CAL OB DISCHRG", 98.0, monotonic_ns=123_000_000_000),
        _observation("OL", 100.0, monotonic_ns=124_000_000_000),
    )
    daemon = _daemon(tmp_path, observations, TelemetryJsonlWriter(tmp_path))

    results = [daemon.poll_once() for _ in observations]

    assert command.call_count == 1
    assert results[2].calculation.event_class == BlackoutKind.BLACKOUT_TEST
    assert results[3].calculation.event_class == BlackoutKind.BLACKOUT_TEST
    history = [json.loads(line) for line in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert [row["kind"] for row in history] == ["self_test_attempt", "self_test"]


def test_uncommanded_cal_is_real_for_safety_and_history(tmp_path: Path) -> None:
    observations = (
        _observation("CAL DISCHRG", 99.0),
        _observation("OL", 100.0, monotonic_ns=2),
    )
    daemon = _daemon(tmp_path, observations, TelemetryJsonlWriter(tmp_path))

    result = daemon.poll_once()
    daemon.poll_once()

    assert result.calculation.event_class == BlackoutKind.BLACKOUT_REAL
    history = [json.loads(line) for line in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert history[0]["kind"] == "blackout"


def test_success_marker_is_one_shot_for_the_next_natural_blackout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    command = Mock()
    monkeypatch.setattr(monitor, "_run_quick_self_test", command)
    observations = (
        _observation("OL", 100.0, monotonic_ns=1_000_000_000, wall_offset_sec=0),
        _observation("OL", 100.0, monotonic_ns=121_000_000_000, wall_offset_sec=1),
        _observation("CAL DISCHRG", 99.0, monotonic_ns=122_000_000_000, wall_offset_sec=2),
        _observation("OL", 100.0, monotonic_ns=123_000_000_000, wall_offset_sec=3),
        _observation("OB DISCHRG", 98.0, monotonic_ns=124_000_000_000, wall_offset_sec=4),
        _observation("OL", 100.0, monotonic_ns=125_000_000_000, wall_offset_sec=5),
    )
    daemon = _daemon(tmp_path, observations, TelemetryJsonlWriter(tmp_path))

    results = [daemon.poll_once() for _ in observations]

    assert results[2].calculation.event_class == BlackoutKind.BLACKOUT_TEST
    assert results[4].calculation.event_class == BlackoutKind.BLACKOUT_REAL
    history = [json.loads(line) for line in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert [row["kind"] for row in history] == ["self_test_attempt", "self_test", "blackout"]


def test_failed_attempt_survives_restart_and_blocks_repeat(tmp_path: Path, monkeypatch) -> None:
    command = Mock(side_effect=RuntimeError("uncertain delivery"))
    monkeypatch.setattr(monitor, "_run_quick_self_test", command)
    observations = (
        _observation("OL", 100.0, monotonic_ns=1_000_000_000),
        _observation("OL", 100.0, monotonic_ns=121_000_000_000),
    )
    for _ in range(2):
        daemon = _daemon(tmp_path, observations, TelemetryJsonlWriter(tmp_path))
        daemon.poll_once()
        daemon.poll_once()
    command.assert_called_once()


def test_real_ob_after_command_overrides_test_attribution(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(monitor, "_run_quick_self_test", Mock())
    observations = (
        _observation("OL", 100.0, monotonic_ns=1_000_000_000),
        _observation("OL", 100.0, monotonic_ns=121_000_000_000),
        _observation("CAL", 99.0, monotonic_ns=122_000_000_000),
        _observation("OB", 98.0, monotonic_ns=123_000_000_000),
    )
    daemon = _daemon(tmp_path, observations, TelemetryJsonlWriter(tmp_path))
    results = [daemon.poll_once() for _ in observations]
    assert results[-1].calculation.event_class == BlackoutKind.BLACKOUT_REAL


def test_quick_test_waits_for_full_charge_same_day(tmp_path: Path, monkeypatch) -> None:
    command = Mock()
    monkeypatch.setattr(monitor, "_run_quick_self_test", command)
    observations = (
        _observation("OL", 99.0, monotonic_ns=1_000_000_000),
        _observation("OL", 99.0, monotonic_ns=121_000_000_000),
        _observation("OL", 100.0, monotonic_ns=122_000_000_000),
    )
    daemon = _daemon(tmp_path, observations, TelemetryJsonlWriter(tmp_path))
    for _ in observations:
        daemon.poll_once()
    command.assert_called_once()


@pytest.mark.parametrize("failure", ["invalid_history", "sync", "wrong_target", "stopping"])
def test_quick_test_skips_when_attempt_cannot_be_safely_dispatched(
    tmp_path: Path, monkeypatch, failure: str
) -> None:
    command = Mock()
    monkeypatch.setattr(monitor, "_run_quick_self_test", command)
    observations = (
        _observation("OL", 100.0, monotonic_ns=1_000_000_000),
        _observation("OL", 100.0, monotonic_ns=121_000_000_000),
    )
    daemon = _daemon(tmp_path, observations, TelemetryJsonlWriter(tmp_path))
    if failure == "invalid_history":
        (tmp_path / "history.jsonl").write_text('{"kind":')
    elif failure == "sync":
        monkeypatch.setattr(
            daemon._telemetry_writer, "record_self_test_attempt", Mock(side_effect=OSError())
        )
    elif failure == "wrong_target":
        daemon.config = Config(model_dir=tmp_path, ups_name="another-ups")
    else:
        daemon._started = True
        daemon._running = False
    daemon.poll_once()
    daemon.poll_once()
    command.assert_not_called()
