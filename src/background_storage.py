"""Ordered, bounded storage work outside the safety polling thread."""

import logging
import queue
import threading
from collections.abc import Callable

logger = logging.getLogger("ups-battery-monitor")
SHUTDOWN_DRAIN_SECONDS = 5.0


def attempt_shutdown_step(
    label: str, action: Callable[[], object], first_error: BaseException | None
) -> BaseException | None:
    try:
        action()
    except BaseException as error:
        if first_error is not None:
            logger.error("Additional shutdown cleanup failed: %s", error, exc_info=True)
        else:
            first_error = error
        logger.error("%s shutdown failed", label, exc_info=True)
    return first_error


class BackgroundStorage:
    def __init__(self, close: Callable[[], None]) -> None:
        self._jobs: queue.Queue[Callable[[], None]] = queue.Queue(maxsize=3600)
        self._stop = threading.Event()
        self._gap = threading.Event()
        self._close = close
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._started = False
        self.skipped = 0

    def start(self) -> None:
        try:
            self._thread.start()
        except RuntimeError:
            self._gap.set()
            logger.exception("Cannot start storage worker; safety polling continues")
        else:
            self._started = True

    def submit(self, job: Callable[[], None]) -> bool:
        try:
            if not self._started:
                raise queue.Full
            self._jobs.put_nowait(job)
        except queue.Full:
            self.skipped += 1
            self._gap.set()
            if self.skipped == 1:
                logger.critical("Storage queue full; samples are being skipped; learning disabled")
            return False
        return True

    @property
    def learning_allowed(self) -> bool:
        return not self._gap.is_set()

    def stop(self) -> None:
        self._stop.set()
        if not self._started:
            self._close()
            return
        self._thread.join(timeout=SHUTDOWN_DRAIN_SECONDS)
        if self._thread.is_alive():
            logger.error(
                "Storage worker still draining: %d queued, %d skipped; model ownership retained",
                self._jobs.qsize(),
                self.skipped,
            )

    def _run(self) -> None:
        try:
            while not self._stop.is_set() or not self._jobs.empty():
                try:
                    job = self._jobs.get(timeout=0.1)
                except queue.Empty:
                    continue
                try:
                    job()
                except Exception:
                    self._gap.set()
                    logger.exception("Storage worker failed; learning disabled")
                finally:
                    self._jobs.task_done()
        finally:
            self._close()
