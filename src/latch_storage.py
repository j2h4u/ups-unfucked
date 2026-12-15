"""Persist the safety latch on the runtime filesystem."""

import logging
from pathlib import Path

from src.application.safety import SafetyLatch, VirtualLbSource
from src.virtual_ups_exporter import _atomic_write_text

logger = logging.getLogger("ups-battery-monitor")


def read_latch(path: Path | None) -> SafetyLatch:
    if path is None:
        return SafetyLatch()
    try:
        source = VirtualLbSource(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return SafetyLatch()
    except (OSError, ValueError) as error:
        logger.error("Cannot restore safety latch: %s", error)
        return SafetyLatch()
    return SafetyLatch(True, source)


class LatchCheckpoint:
    def __init__(self, path: Path | None) -> None:
        self.path = path
        self.saved: SafetyLatch | None = read_latch(path)

    @property
    def initial(self) -> SafetyLatch:
        assert self.saved is not None
        return self.saved

    def save_if_changed(self, latch: SafetyLatch) -> None:
        if self.path is None or latch == self.saved:
            return
        try:
            if latch.source is None:
                self.path.unlink(missing_ok=True)
            else:
                _atomic_write_text(self.path, latch.source.value, mode=0o600, byte_limit=64)
        except OSError as error:
            logger.error("Cannot persist safety latch: %s", error)
            self.saved = None
            return
        self.saved = latch
