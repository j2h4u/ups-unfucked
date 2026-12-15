"""Persist the safety latch on the runtime filesystem."""

import logging
from pathlib import Path

from src.adapters.atomic_file import atomic_write_text
from src.adapters.deadline import DeadlineExceeded, SafetyPublicationError, run_with_deadline
from src.application.safety import SafetyLatch, VirtualLbSource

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
    def __init__(self, path: Path | None, *, deadline_s: float = 0.5) -> None:
        self.path = path
        self.deadline_s = deadline_s
        self.saved: SafetyLatch | None = read_latch(path)

    @property
    def initial(self) -> SafetyLatch:
        assert self.saved is not None
        return self.saved

    def save_if_changed(self, latch: SafetyLatch) -> None:
        if self.path is None or latch == self.saved:
            return
        try:
            run_with_deadline(
                lambda: self._write(latch),
                deadline_s=self.deadline_s,
                operation_name="latch checkpoint",
            )
        except DeadlineExceeded as error:
            if error.operation_name != "latch checkpoint":
                self.saved = None
                raise
            logger.error("Cannot persist safety latch: %s", error)
            self.saved = None
            return
        except (OSError, SafetyPublicationError) as error:
            logger.error("Cannot persist safety latch: %s", error)
            self.saved = None
            return
        self.saved = latch

    def _write(self, latch: SafetyLatch) -> None:
        assert self.path is not None
        if latch.source is None:
            self.path.unlink(missing_ok=True)
        else:
            atomic_write_text(self.path, latch.source.value, mode=0o600, byte_limit=64)
