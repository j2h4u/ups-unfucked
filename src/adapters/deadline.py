"""One signal owner for nested publication deadlines and an existing alarm."""

import os
import signal
import threading
import time
from collections.abc import Callable
from types import FrameType


class SafetyPublicationError(RuntimeError):
    """The complete virtual safety state could not be published atomically."""


class DeadlineExceeded(TimeoutError):
    def __init__(self, name: str, duration: float) -> None:
        super().__init__(f"{name} exceeded {duration:.3f}s deadline")
        self.operation_name = name


class _AlarmOwner:
    def __init__(self) -> None:
        self.handler = signal.getsignal(signal.SIGALRM)
        remaining, self.interval = signal.getitimer(signal.ITIMER_REAL)
        self.prior_due = time.monotonic() + remaining if remaining > 0 else None
        self.deadlines: list[tuple[float, str, float]] = []

    def arm(self) -> None:
        deadlines = [entry[0] for entry in self.deadlines]
        if self.prior_due is not None:
            deadlines.append(self.prior_due)
        signal.setitimer(signal.ITIMER_REAL, max(0.000001, min(deadlines) - time.monotonic()))

    def alarm(self, signum: int, frame: FrameType | None) -> None:
        if not self.deadlines:
            return
        now = time.monotonic()
        deadline, name, duration = min(self.deadlines)
        if deadline <= now or self.prior_due is None or self.prior_due > now:
            raise DeadlineExceeded(name, duration)
        self._deliver_prior(signum, frame, now)
        self.arm()

    def _deliver_prior(self, signum: int, frame: FrameType | None, now: float) -> None:
        assert self.prior_due is not None
        if self.interval > 0:
            elapsed = now - self.prior_due
            self.prior_due += (int(elapsed / self.interval) + 1) * self.interval
        else:
            self.prior_due = None
        if callable(self.handler):
            self.handler(signum, frame)
        elif self.handler == signal.SIG_DFL:
            signal.signal(signal.SIGALRM, signal.SIG_DFL)
            os.kill(os.getpid(), signal.SIGALRM)

    def restore(self, *, completed: bool) -> None:
        try:
            signal.setitimer(signal.ITIMER_REAL, 0.0)
        finally:
            signal.signal(signal.SIGALRM, self.handler)
        if not completed and self.interval == 0 and self.prior_due is not None:
            if self.prior_due <= time.monotonic():
                self.prior_due = None
        if self.prior_due is not None:
            signal.setitimer(
                signal.ITIMER_REAL, max(0.000001, self.prior_due - time.monotonic()), self.interval
            )


_owner: _AlarmOwner | None = None


def run_with_deadline(
    operation: Callable[[], None], *, deadline_s: float, operation_name: str
) -> None:
    """Run a filesystem operation within the earliest active main-thread deadline."""
    global _owner
    if threading.current_thread() is not threading.main_thread():
        raise SafetyPublicationError("bounded safety publication requires the process main thread")
    root = _owner is None
    if root:
        owner = _AlarmOwner()
        signal.signal(signal.SIGALRM, owner.alarm)
        _owner = owner
    assert _owner is not None
    owner = _owner
    entry = (time.monotonic() + deadline_s, operation_name, deadline_s)
    owner.deadlines.append(entry)
    completed = False
    primary: BaseException | None = None
    try:
        owner.arm()
        operation()
        completed = True
    except BaseException as error:
        primary = error
        raise
    finally:
        owner.deadlines.remove(entry)
        try:
            if root:
                owner.restore(completed=completed)
            else:
                owner.arm()
        except BaseException as error:
            if primary is None:
                raise
            primary.add_note(f"Cannot restore publication alarm: {error}")
        finally:
            if root:
                _owner = None
