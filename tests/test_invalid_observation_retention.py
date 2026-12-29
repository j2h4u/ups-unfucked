import json
import time
from dataclasses import replace
from threading import Event
from unittest.mock import Mock

import pytest

from src.latch_storage import LatchCheckpoint
from src.monitor import MonitorDaemon, RuntimeDependencies
from src.monitor_config import Config
from src.runtime_repository import RuntimeRepository
from src.virtual_ups_exporter import SafetyPublicationError
from tests.monitor_steps import poll_once, run_poll_iteration
from tests.repository_wait import wait_idle
from tests.test_runtime_cutover import _Model, _observation, _Publisher, _Telemetry


def _fake_daemon(tmp_path, observations, repository, *, latch_path=None):
    return MonitorDaemon(
        Config(model_dir=tmp_path),
        RuntimeDependencies(_Telemetry(observations), _Model(), _Publisher(), repository),
        checkpoint=LatchCheckpoint(latch_path),
    )


def _real_daemon(tmp_path, observations, error_event):
    config = Config(model_dir=tmp_path)
    model = _Model()
    publisher = _Publisher()

    def on_error(error):
        publisher.record_channel_error("storage", error)
        error_event.set()

    repository = RuntimeRepository(
        config, model, on_error=on_error, clear_error=lambda: None, restore_recharge=lambda *_: None
    )
    daemon = MonitorDaemon(
        config, RuntimeDependencies(_Telemetry(observations), model, publisher, repository)
    )
    daemon.start()
    return daemon, repository


@pytest.mark.parametrize("status", ["OB DISCHRG", "OL"])
def test_invalid_measurement_retains_physical_status_before_failure_handling(tmp_path, status):
    observation = replace(_observation(status, 80.0), battery_voltage_v=None)
    writer = Mock()
    daemon = _fake_daemon(tmp_path, (observation,), writer)
    daemon._publisher.handle_poll_failure = Mock()
    order = Mock()
    order.attach_mock(daemon._publisher.handle_poll_failure, "failure")
    order.attach_mock(writer.observe, "observe")

    assert run_poll_iteration(daemon) == (True, False)
    assert [call[0] for call in order.mock_calls] == ["observe", "failure"]
    assert writer.observe.call_args.args[0] == observation
    assert writer.observe.call_args.args[3] is False


def test_run_stops_when_invalid_ob_retention_fails(tmp_path):
    observation = replace(_observation("OB", 80.0), battery_voltage_v=None)
    repository = Mock()
    repository.observe.side_effect = RuntimeError("retain failed")
    daemon = _fake_daemon(tmp_path, (observation,), repository)
    failure = SafetyPublicationError("synthetic write failed")
    daemon._publisher.handle_poll_failure = Mock(side_effect=failure)
    daemon._notifier = Mock()

    with pytest.raises(RuntimeError, match="retain failed"):
        daemon.run()

    daemon._publisher.handle_poll_failure.assert_not_called()
    repository.observe.assert_called_once()
    repository.stop.assert_called_once()
    assert daemon._notifier.call_args_list == [(("STOPPING=1",), {})]


def test_invalid_ob_retention_failure_surfaces_after_successful_failure_handling(tmp_path):
    observation = replace(_observation("OB", 80.0), battery_voltage_v=None)
    repository = Mock()
    repository.observe.side_effect = RuntimeError("retain failed")
    daemon = _fake_daemon(tmp_path, (observation,), repository)
    daemon._publisher.handle_poll_failure = Mock()

    with pytest.raises(RuntimeError, match="retain failed"):
        run_poll_iteration(daemon)
    repository.observe.assert_called_once()


def test_model_snapshot_failure_retains_sample_and_runs_poll_loss_handling(tmp_path):
    observation = _observation("OB", 80.0)
    repository = Mock()
    daemon = _fake_daemon(tmp_path, (observation,), repository)
    daemon._model.current_snapshot = Mock(side_effect=OSError("model unavailable"))
    daemon._publisher.handle_poll_failure = Mock()

    assert run_poll_iteration(daemon) == (True, False)
    repository.observe.assert_called_once()
    assert repository.observe.call_args.args[0] == observation
    daemon._publisher.handle_poll_failure.assert_called_once()


@pytest.mark.parametrize("mode", ["invalid", "missing"])
def test_failed_fail_safe_is_invalidated_and_logged_once(tmp_path, caplog, mode):
    observation = replace(_observation("OB", 80.0), battery_voltage_v=None)
    repository = Mock()
    daemon = _fake_daemon(tmp_path, (observation,), repository)
    if mode == "missing":
        daemon._telemetry.read = Mock(side_effect=OSError("lost read"))
    daemon._publisher.handle_poll_failure = Mock(side_effect=SafetyPublicationError("write failed"))
    daemon._publisher.invalidate_output = Mock()

    with pytest.raises(SafetyPublicationError, match="write failed"):
        run_poll_iteration(daemon)

    daemon._publisher.invalidate_output.assert_called_once()
    events = [getattr(record, "event_type", None) for record in caplog.records]
    assert events.count("safety_fail_safe_failed") == 1
    assert "safety_publication_failed" not in events
    assert repository.observe.call_count == (mode == "invalid")


def test_invalid_ob_and_ol_are_written_to_real_journal(tmp_path):
    outage = replace(_observation("OB", 80.0), battery_voltage_v=None)
    online = replace(_observation("OL", 80.0, wall_offset_sec=1), battery_voltage_v=None)
    daemon, repository = _real_daemon(tmp_path, (outage, online), Event())
    try:
        assert wait_idle(repository, 3)
        assert run_poll_iteration(daemon) == (True, False)
        assert run_poll_iteration(daemon) == (True, False)
        assert wait_idle(repository, 3)
    finally:
        daemon.shutdown()
    rows = [json.loads(line) for line in (tmp_path / "telemetry.jsonl").read_text().splitlines()]
    assert [(row["status"], row["battery_v"]) for row in rows] == [("OB", None), ("OL", None)]


def test_sustained_raw_low_reserve_is_confirmed_after_two_seconds(tmp_path):
    low = replace(_observation("OB", 50.0), battery_voltage_v=10.8)
    writer = Mock()
    daemon = _fake_daemon(tmp_path, (low, low, low), writer)
    daemon._ema = Mock(voltage=13.3, load=20.0)
    daemon._monotonic_clock = Mock(side_effect=[0, 0, 0, 1, 1, 1, 2, 2, 2])

    assert not poll_once(daemon).calculation.next_latch.virtual_lb
    assert not poll_once(daemon).calculation.next_latch.virtual_lb
    assert poll_once(daemon).calculation.next_latch.virtual_lb


def test_raw_low_transient_does_not_latch(tmp_path):
    low = replace(_observation("OB", 50.0), battery_voltage_v=10.8)
    normal = _observation("OB", 50.0)
    writer = Mock()
    daemon = _fake_daemon(tmp_path, (low, normal), writer)
    daemon._ema = Mock(voltage=13.3, load=20.0)
    daemon._monotonic_clock = Mock(return_value=0)

    assert not poll_once(daemon).calculation.next_latch.virtual_lb
    assert not poll_once(daemon).calculation.next_latch.virtual_lb


def test_latch_survives_restart_until_online(tmp_path):
    path = tmp_path / "ups.dev.latch"
    low = replace(_observation("OB", 50.0), battery_voltage_v=10.8)
    normal = _observation("OB", 50.0)
    online = _observation("OL", 80.0)
    writer = Mock()
    first = _fake_daemon(tmp_path, (low,), writer, latch_path=path)
    assert poll_once(first).calculation.next_latch.virtual_lb
    assert path.exists()

    restarted = _fake_daemon(tmp_path, (normal, online), writer, latch_path=path)
    assert poll_once(restarted).calculation.next_latch.virtual_lb
    assert not poll_once(restarted).calculation.next_latch.virtual_lb
    assert not path.exists()


def test_latch_write_failure_does_not_prevent_publication(tmp_path, monkeypatch):
    low = replace(_observation("OB", 50.0), battery_voltage_v=10.8)
    writer = Mock()
    daemon = _fake_daemon(tmp_path, (low,), writer, latch_path=tmp_path / "ups.dev.latch")
    monkeypatch.setattr("src.latch_storage.atomic_write_text", Mock(side_effect=OSError("failed")))

    assert poll_once(daemon).publication.virtual_status_token == "OB DISCHRG LB"
    assert len(daemon._publisher.publications) == 1


def test_uncertain_latch_write_reconciles_even_if_latch_returns_to_old_value(tmp_path, monkeypatch):
    from src.application.safety import SafetyLatch, VirtualLbSource
    from src.latch_storage import LatchCheckpoint

    path = tmp_path / "latch"
    old = SafetyLatch()
    low = SafetyLatch(True, VirtualLbSource.HARD_FLOOR)

    def visible_then_fail(path, text, **_kwargs):
        path.write_text(text)
        raise OSError("directory sync failed")

    monkeypatch.setattr("src.latch_storage.atomic_write_text", visible_then_fail)
    checkpoint = LatchCheckpoint(path)
    checkpoint.save_if_changed(low)
    assert checkpoint.saved is None
    assert path.exists()
    checkpoint.save_if_changed(old)
    assert checkpoint.saved == old
    assert not path.exists()


@pytest.mark.parametrize("clearing", [False, True])
def test_latch_timeout_is_nonfatal_and_retries(tmp_path, monkeypatch, clearing):
    from src.application.safety import SafetyLatch, VirtualLbSource
    from src.latch_storage import read_latch

    path = tmp_path / "latch"
    low = SafetyLatch(True, VirtualLbSource.HARD_FLOOR)
    if clearing:
        path.write_text(low.source.value)
    checkpoint = LatchCheckpoint(path, deadline_s=0.02)
    desired = SafetyLatch() if clearing else low
    original = checkpoint._write

    def blocked(latch):
        time.sleep(0.2)
        original(latch)

    monkeypatch.setattr(checkpoint, "_write", blocked)
    checkpoint.save_if_changed(desired)
    assert checkpoint.saved is None
    monkeypatch.setattr(checkpoint, "_write", original)
    checkpoint.save_if_changed(desired)
    assert checkpoint.saved == desired
    assert read_latch(path) == desired


def test_latch_checkpoint_does_not_swallow_earlier_deadline(tmp_path, monkeypatch):
    from src.adapters.deadline import run_with_deadline
    from src.application.safety import SafetyLatch, VirtualLbSource

    checkpoint = LatchCheckpoint(tmp_path / "latch", deadline_s=0.2)
    monkeypatch.setattr(checkpoint, "_write", lambda _latch: time.sleep(0.2))
    low = SafetyLatch(True, VirtualLbSource.HARD_FLOOR)
    with pytest.raises(TimeoutError, match="outer.*deadline"):
        run_with_deadline(
            lambda: checkpoint.save_if_changed(low), deadline_s=0.02, operation_name="outer"
        )


def test_latch_filesystem_timeout_is_nonfatal(tmp_path, monkeypatch):
    from src.application.safety import SafetyLatch, VirtualLbSource

    checkpoint = LatchCheckpoint(tmp_path / "latch")
    monkeypatch.setattr(checkpoint, "_write", Mock(side_effect=TimeoutError("filesystem")))
    checkpoint.save_if_changed(SafetyLatch(True, VirtualLbSource.HARD_FLOOR))
    assert checkpoint.saved is None


def test_torn_live_journal_does_not_stop_safety_poll(tmp_path):
    path = tmp_path / "telemetry.jsonl"
    error_event = Event()
    daemon, repository = _real_daemon(tmp_path, (_observation("OB", 80.0),), error_event)
    try:
        assert wait_idle(repository, 3)
        path.write_text('{"torn":', encoding="utf-8")
        assert run_poll_iteration(daemon) == (True, True)
        assert error_event.wait(3)
        assert len(daemon._publisher.publications) == 1
        assert daemon._publisher.channels[-1][0] == "storage"
    finally:
        daemon.shutdown()
    assert path.read_text(encoding="utf-8") == '{"torn":'


def test_poll_failure_breaks_raw_low_confirmation(tmp_path):
    low = replace(_observation("OB", 50.0), battery_voltage_v=10.8)
    writer = Mock()
    daemon = _fake_daemon(tmp_path, (), writer)
    daemon._telemetry.read = Mock(side_effect=[low, TimeoutError("lost"), low])
    daemon._ema = Mock(voltage=13.3, load=20.0)
    daemon._monotonic_clock = Mock(return_value=0)

    assert run_poll_iteration(daemon) == (True, True)
    daemon._monotonic_clock.return_value = 1
    assert run_poll_iteration(daemon) == (True, False)
    daemon._monotonic_clock.return_value = 4
    assert run_poll_iteration(daemon) == (True, True)
    assert not daemon._latch.virtual_lb
