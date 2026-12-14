"""Run the UPS self-test command without blocking safety publications."""

import logging
import queue
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from src.adapters.telemetry_jsonl import TelemetryJsonlWriter
from src.adapters.telemetry_jsonl import read as read_telemetry
from src.monitor_config import Config

logger = logging.getLogger("ups-battery-monitor")


def record_due_self_test(
    config: Config, writer: TelemetryJsonlWriter, now: datetime, allowed: Callable[[], bool]
) -> bool:
    if (config.ups_name, config.nut_host, config.nut_port) != ("cyberpower", "localhost", 3493):
        return False
    cutoff = now - timedelta(days=14)
    if (
        has_recent_quick_test_or_blackout(config.model_dir / "telemetry.jsonl", cutoff)
        or writer.recent_self_test_attempt(cutoff)
        or not allowed()
    ):
        return False
    writer.record_self_test_attempt(now)
    return True


def has_recent_quick_test_or_blackout(path: Path, cutoff: datetime) -> bool:
    if not path.exists():
        return False
    for record in read_telemetry(path).records:
        status = record["status"]
        if not isinstance(status, str) or not {"OB", "CAL"}.intersection(status.split()):
            continue
        at = record["at"]
        if not isinstance(at, str):
            raise ValueError("telemetry timestamp is invalid")
        if datetime.fromisoformat(at.removesuffix("Z") + "+00:00") >= cutoff:
            return True
    return False


class SelfTestDispatch:
    def __init__(self, monotonic: Callable[[], float]) -> None:
        self._monotonic = monotonic
        self._results: queue.SimpleQueue[float | None] = queue.SimpleQueue()
        self.in_flight = False
        self.attribution_allowed = False

    def start(self, command: Callable[[], None]) -> None:
        self.in_flight = True
        self.attribution_allowed = True
        self._run(command)

    def _run(self, command: Callable[[], None]) -> None:
        try:
            command()
        except (OSError, RuntimeError, subprocess.SubprocessError):
            logger.warning("Quick UPS self-test skipped: NUT command failed")
            self._results.put(None)
        else:
            self._results.put(self._monotonic())

    def collect(self) -> float | None:
        try:
            completed = self._results.get_nowait()
        except queue.Empty:
            return None
        self.in_flight = False
        allowed = self.attribution_allowed
        self.attribution_allowed = False
        return completed if allowed else None
