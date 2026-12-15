"""Run the UPS self-test command without blocking safety publications."""

import logging
import subprocess
import threading
from collections.abc import Callable
from datetime import datetime, timedelta
from enum import StrEnum

from src.monitor_config import Config

logger = logging.getLogger("ups-battery-monitor")


def record_due_self_test(
    config: Config,
    now: datetime,
    latest_activity: datetime | None,
    record_attempt: Callable[[datetime], None],
    allowed: Callable[[], bool],
) -> bool:
    if (config.ups_name, config.nut_host, config.nut_port) != ("cyberpower", "localhost", 3493):
        return False
    cutoff = now - timedelta(days=14)
    if (latest_activity is not None and latest_activity >= cutoff) or not allowed():
        return False
    record_attempt(now)
    return True


class DispatchPhase(StrEnum):
    IDLE = "idle"
    PREPARING = "preparing"
    ADMITTED = "admitted"
    RESULT = "result"


class DispatchOutcome(StrEnum):
    CANCELLED = "cancelled"
    UNCERTAIN = "uncertain"
    SUCCESS = "success"


class SelfTestDispatch:
    def __init__(self, monotonic: Callable[[], float]) -> None:
        self._monotonic = monotonic
        self._completed: float | None = None
        self.lock = threading.RLock()
        self.phase = DispatchPhase.IDLE
        self.outcome: DispatchOutcome | None = None
        self.attribution_allowed = False

    @property
    def in_flight(self) -> bool:
        with self.lock:
            return self.phase != DispatchPhase.IDLE

    def start(self, command: Callable[[], None]) -> None:
        with self.lock:
            self.phase = DispatchPhase.PREPARING
            self.outcome = None
            self.attribution_allowed = True
        self._run(command)

    def admit(self, allowed: Callable[[], bool]) -> bool:
        with self.lock:
            if self.phase != DispatchPhase.PREPARING or not allowed():
                return False
            self.phase = DispatchPhase.ADMITTED
            return True

    def revoke(self) -> None:
        with self.lock:
            self.attribution_allowed = False

    def _run(self, command: Callable[[], None]) -> None:
        try:
            command()
        except (OSError, RuntimeError, subprocess.SubprocessError):
            logger.warning("Quick UPS self-test skipped: NUT command failed")
            completed = None
        else:
            completed = self._monotonic()
        with self.lock:
            if self.phase != DispatchPhase.ADMITTED:
                completed = None
            self.outcome = (
                DispatchOutcome.SUCCESS
                if completed is not None
                else DispatchOutcome.UNCERTAIN
                if self.phase == DispatchPhase.ADMITTED
                else DispatchOutcome.CANCELLED
            )
            self.phase = DispatchPhase.RESULT
            self._completed = completed

    def collect(self) -> float | None:
        with self.lock:
            if self.phase != DispatchPhase.RESULT:
                return None
            completed = self._completed
            self._completed = None
            self.phase = DispatchPhase.IDLE
            self.outcome = None
            allowed = self.attribution_allowed
            self.attribution_allowed = False
            return completed if allowed else None
