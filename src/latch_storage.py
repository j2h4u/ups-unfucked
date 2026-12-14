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


def save_latch(path: Path | None, latch: SafetyLatch, saved: SafetyLatch) -> SafetyLatch:
    if path is None or latch == saved:
        return saved
    try:
        if latch.source is None:
            path.unlink(missing_ok=True)
        else:
            _atomic_write_text(path, latch.source.value, mode=0o600, byte_limit=64)
    except OSError as error:
        logger.error("Cannot persist safety latch: %s", error)
        return saved
    return latch
