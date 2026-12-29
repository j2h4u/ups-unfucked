"""Real-time sampling continues across blocked serial output and checkpoint work."""

import json
import threading
import time
from dataclasses import replace

import pytest

from src.application.safety import SafetyLatch
from src.monitor import MonitorDaemon, RuntimeDependencies
from src.monitor_config import Config
from src.runtime_repository import RuntimeRepository
from src.virtual_ups_exporter import SafetyPublicationError
from tests.test_runtime_cutover import _Model, _observation, _Publisher


def _wait_for_count(items, count):
    deadline = time.monotonic() + 8
    while len(items) < count:
        assert time.monotonic() < deadline
        time.sleep(0.01)


def _record_admissions(repository, retained):
    observe = repository.observe

    def record(observation, *args):
        observe(observation, *args)
        retained.append(observation)

    repository.observe = record


@pytest.mark.parametrize("final_status", ["OB DISCHRG", "OL"])
def test_sampler_admits_ordered_reads_while_output_and_checkpoint_wait(tmp_path, final_status):
    reads = []
    retained = []
    publish_entered, publish_release, checkpoint_entered, checkpoint_release = (
        threading.Event() for _ in range(4)
    )

    class Telemetry:
        def read(self):
            index = len(reads)
            reads.append(time.monotonic())
            status = final_status if index >= 3 else "OB DISCHRG"
            return replace(
                _observation(status, 30.0, wall_offset_sec=index, monotonic_ns=time.monotonic_ns()),
                battery_voltage_v=10.8 if index == 0 else 13.3,
            )

    class Publisher(_Publisher):
        def publish(self, context):
            if not self.publications:
                publish_entered.set()
                assert publish_release.wait(8)
            return super().publish(context)

    class Checkpoint:
        initial = SafetyLatch()

        def save_if_changed(self, latch):
            if not checkpoint_entered.is_set():
                checkpoint_entered.set()
                assert checkpoint_release.wait(8)

    model = _Model()
    config = Config(model_dir=tmp_path)
    repository = RuntimeRepository(
        config,
        model,
        on_error=lambda error: None,
        clear_error=lambda: None,
        restore_recharge=lambda start, last: None,
    )
    _record_admissions(repository, retained)
    publisher = Publisher()
    daemon = MonitorDaemon(
        config,
        RuntimeDependencies(Telemetry(), model, publisher, repository),
        checkpoint=Checkpoint(),
    )
    errors = []

    def control():
        try:
            assert publish_entered.wait(3)
            _wait_for_count(reads, 3)
            _wait_for_count(retained, 3)
            publish_release.set()
            assert checkpoint_entered.wait(3)
            _wait_for_count(reads, 5)
            _wait_for_count(retained, 5)
            checkpoint_release.set()
            _wait_for_count(publisher.publications, 2)
        except BaseException as error:
            errors.append(error)
        finally:
            daemon.request_stop()
            publish_release.set()
            checkpoint_release.set()

    controller = threading.Thread(target=control)
    controller.start()
    daemon.run()
    controller.join()
    assert not errors
    assert len(reads) >= 5
    assert all(0.7 <= b - a <= 1.3 for a, b in zip(reads, reads[1:], strict=False))
    rows = [json.loads(line) for line in (tmp_path / "telemetry.jsonl").read_text().splitlines()]
    assert [item["at"] for item in rows] == [
        f"2026-08-22T00:00:{index:02d}Z" for index in range(len(retained))
    ]
    assert publisher.publications[0].virtual_status_token == "OB DISCHRG LB"
    expected = "OL" if final_status == "OL" else "OB DISCHRG LB"
    assert publisher.publications[-1].virtual_status_token == expected


def test_fatal_publication_drains_admitted_samples_and_stops_sampler(tmp_path):
    retained = []
    entered, release = threading.Event(), threading.Event()

    class Telemetry:
        def read(self):
            index = len(retained)
            return _observation("OB", 30.0, wall_offset_sec=index, monotonic_ns=time.monotonic_ns())

    class Publisher(_Publisher):
        def publish(self, context):
            entered.set()
            assert release.wait(8)
            raise SafetyPublicationError("injected fatal publication")

    model = _Model()
    config = Config(model_dir=tmp_path)
    repository = RuntimeRepository(
        config,
        model,
        on_error=lambda error: None,
        clear_error=lambda: None,
        restore_recharge=lambda start, last: None,
    )
    _record_admissions(repository, retained)
    daemon = MonitorDaemon(config, RuntimeDependencies(Telemetry(), model, Publisher(), repository))

    def control():
        assert entered.wait(3)
        try:
            _wait_for_count(retained, 3)
        finally:
            release.set()

    controller = threading.Thread(target=control)
    controller.start()
    with pytest.raises(SafetyPublicationError, match="injected fatal"):
        daemon.run()
    controller.join()
    count = len(retained)
    time.sleep(1.1)
    assert len(retained) == count >= 3
    rows = [json.loads(line) for line in (tmp_path / "telemetry.jsonl").read_text().splitlines()]
    assert [row["at"] for row in rows] == [
        f"2026-08-22T00:00:{index:02d}Z" for index in range(count)
    ]


def test_inflight_read_does_not_supersede_completed_observation(tmp_path):
    entered, release = threading.Event(), threading.Event()
    first = _observation("OB", 30.0)

    class Telemetry:
        def __init__(self):
            self.count = 0

        def read(self):
            self.count += 1
            if self.count == 2:
                entered.set()
                assert release.wait(3)
            return first

    model = _Model()
    publisher = _Publisher()
    repository = RuntimeRepository(
        Config(model_dir=tmp_path),
        model,
        on_error=lambda error: None,
        clear_error=lambda: None,
        restore_recharge=lambda start, last: None,
    )
    daemon = MonitorDaemon(
        Config(model_dir=tmp_path), RuntimeDependencies(Telemetry(), model, publisher, repository)
    )
    daemon.start()
    item = daemon._acquire()
    reader = threading.Thread(target=daemon._acquire)
    reader.start()
    try:
        assert entered.wait(2)
        assert daemon._process_acquisition(item) == (True, True)
        assert len(publisher.publications) == 1
    finally:
        release.set()
        reader.join(3)
        daemon.shutdown()
