import json
from dataclasses import replace
from unittest.mock import Mock

import pytest

from src.adapters.telemetry_jsonl import TelemetryJsonlWriter
from tests.test_runtime_cutover import _daemon, _observation


@pytest.mark.parametrize("status", ["OB DISCHRG", "OL"])
def test_invalid_measurement_retains_physical_status_after_failure_handling(tmp_path, status):
    observation = replace(_observation(status, 80.0), battery_voltage_v=None)
    writer = Mock()
    writer.take_completed_episode.return_value = None
    daemon = _daemon(tmp_path, (observation,), writer)
    daemon._publisher.handle_poll_failure = Mock()
    order = Mock()
    order.attach_mock(daemon._publisher.handle_poll_failure, "failure")
    order.attach_mock(writer.write, "write")

    assert daemon._run_poll_iteration() == (True, False)
    assert [call[0] for call in order.mock_calls] == ["failure", "write"]
    assert writer.write.call_args.args[0] == observation


def test_invalid_ob_and_ol_are_written_to_real_journal(tmp_path):
    outage = replace(_observation("OB", 80.0), battery_voltage_v=None)
    online = replace(_observation("OL", 80.0, wall_offset_sec=1), battery_voltage_v=None)
    daemon = _daemon(tmp_path, (outage, online), TelemetryJsonlWriter(tmp_path))

    assert daemon._run_poll_iteration() == (True, False)
    assert daemon._run_poll_iteration() == (True, False)
    rows = [json.loads(line) for line in (tmp_path / "telemetry.jsonl").read_text().splitlines()]
    assert [(row["status"], row["battery_v"]) for row in rows] == [("OB", None), ("OL", None)]


def test_sustained_raw_low_reserve_is_confirmed_after_two_seconds(tmp_path):
    low = replace(_observation("OB", 50.0), battery_voltage_v=10.8)
    writer = Mock()
    writer.take_completed_episode.return_value = None
    daemon = _daemon(tmp_path, (low, low, low), writer)
    daemon._ema = Mock(voltage=13.3, load=20.0)
    daemon._monotonic_clock = Mock(side_effect=[0, 0, 0, 1, 1, 1, 2, 2, 2])

    assert not daemon.poll_once().calculation.next_latch.virtual_lb
    assert not daemon.poll_once().calculation.next_latch.virtual_lb
    assert daemon.poll_once().calculation.next_latch.virtual_lb


def test_raw_low_transient_does_not_latch(tmp_path):
    low = replace(_observation("OB", 50.0), battery_voltage_v=10.8)
    normal = _observation("OB", 50.0)
    writer = Mock()
    writer.take_completed_episode.return_value = None
    daemon = _daemon(tmp_path, (low, normal), writer)
    daemon._ema = Mock(voltage=13.3, load=20.0)
    daemon._monotonic_clock = Mock(return_value=0)

    assert not daemon.poll_once().calculation.next_latch.virtual_lb
    assert not daemon.poll_once().calculation.next_latch.virtual_lb


def test_latch_survives_restart_until_online(tmp_path):
    path = tmp_path / "ups.dev.latch"
    low = replace(_observation("OB", 50.0), battery_voltage_v=10.8)
    normal = _observation("OB", 50.0)
    online = _observation("OL", 80.0)
    writer = Mock()
    writer.take_completed_episode.return_value = None
    first = _daemon(tmp_path, (low,), writer)
    first._latch_path = path
    assert first.poll_once().calculation.next_latch.virtual_lb
    assert path.exists()

    restarted = _daemon(tmp_path, (normal, online), writer)
    restarted._latch_path = path
    restarted._latch = restarted._read_latch()
    restarted._saved_latch = restarted._latch
    assert restarted.poll_once().calculation.next_latch.virtual_lb
    assert not restarted.poll_once().calculation.next_latch.virtual_lb
    assert not path.exists()


def test_latch_write_failure_does_not_prevent_publication(tmp_path, monkeypatch):
    low = replace(_observation("OB", 50.0), battery_voltage_v=10.8)
    writer = Mock()
    writer.take_completed_episode.return_value = None
    daemon = _daemon(tmp_path, (low,), writer)
    daemon._latch_path = tmp_path / "ups.dev.latch"
    monkeypatch.setattr("src.latch_storage._atomic_write_text", Mock(side_effect=OSError("failed")))

    assert daemon.poll_once().publication.virtual_status_token == "OB DISCHRG LB"
    assert len(daemon._publisher.publications) == 1


def test_torn_live_journal_does_not_stop_safety_poll(tmp_path):
    writer = TelemetryJsonlWriter(tmp_path)
    path = tmp_path / "telemetry.jsonl"
    path.write_text('{"torn":', encoding="utf-8")
    daemon = _daemon(tmp_path, (_observation("OB", 80.0),), writer)

    assert daemon._run_poll_iteration() == (True, True)
    assert len(daemon._publisher.publications) == 1
    assert daemon._publisher.channels[-1][0] == "storage"
    assert path.read_text(encoding="utf-8") == '{"torn":'


def test_poll_failure_breaks_raw_low_confirmation(tmp_path):
    low = replace(_observation("OB", 50.0), battery_voltage_v=10.8)
    writer = Mock()
    writer.take_completed_episode.return_value = None
    daemon = _daemon(tmp_path, (), writer)
    daemon._telemetry.read = Mock(side_effect=[low, TimeoutError("lost"), low])
    daemon._ema = Mock(voltage=13.3, load=20.0)
    daemon._monotonic_clock = Mock(return_value=0)

    assert daemon._run_poll_iteration() == (True, True)
    daemon._monotonic_clock.return_value = 1
    assert daemon._run_poll_iteration() == (True, False)
    daemon._monotonic_clock.return_value = 4
    assert daemon._run_poll_iteration() == (True, True)
    assert not daemon._latch.virtual_lb
