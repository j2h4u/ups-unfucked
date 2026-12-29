"""An uncertain attempt write must not authorize a repeated UPS command."""

import json
import os
import stat
import time
from pathlib import Path

from src.monitor import MonitorDaemon, RuntimeDependencies
from src.monitor_config import Config
from src.runtime_repository import RuntimeRepository
from tests.monitor_steps import poll_once
from tests.repository_wait import wait_idle
from tests.test_runtime_cutover import _Model, _observation, _Publisher, _Telemetry


def test_attempt_directory_sync_failure_reloads_history_before_retry(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("src.runtime_repository._RETRY_SECONDS", 0.01)
    original_fsync = os.fsync
    failed = False

    def fail_directory_once(fd):
        nonlocal failed
        if stat.S_ISDIR(os.fstat(fd).st_mode) and not failed:
            failed = True
            raise OSError("directory sync failed after append")
        original_fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory_once)
    commands = []
    monkeypatch.setattr("src.monitor._run_quick_self_test", lambda allowed: commands.append(True))
    config = Config(model_dir=tmp_path, ema_window_sec=1)
    model = _Model()
    errors = []
    repository = RuntimeRepository(
        config,
        model,
        on_error=errors.append,
        clear_error=lambda: None,
        restore_recharge=lambda start, last: None,
    )
    observations = tuple(
        _observation("OL", 100.0, monotonic_ns=i * 1_000_000_000, wall_offset_sec=i)
        for i in range(3)
    )
    daemon = MonitorDaemon(
        config, RuntimeDependencies(_Telemetry(observations), model, _Publisher(), repository)
    )
    repository.set_self_test_callback(daemon._maybe_run_quick_self_test)
    daemon.start()
    try:
        assert wait_idle(repository, 2)
        poll_once(daemon)
        assert wait_idle(repository, 2)
        poll_once(daemon)
        assert wait_idle(repository, 2)
        deadline = time.monotonic() + 2
        while not repository.learning_allowed and time.monotonic() < deadline:
            time.sleep(0.01)
        assert repository.learning_allowed
        poll_once(daemon)
        assert wait_idle(repository, 2)
    finally:
        daemon.shutdown()
    history = [json.loads(line) for line in (tmp_path / "history.jsonl").read_text().splitlines()]
    assert failed and errors
    assert [row["kind"] for row in history] == ["self_test_attempt"]
    assert not commands
