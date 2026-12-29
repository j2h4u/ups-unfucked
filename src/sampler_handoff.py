"""Own acquisition cadence and bounded latest-output handoff."""

import math
import threading
from collections.abc import Callable
from dataclasses import dataclass, replace

from src.application.publication_freshness import PollPublicationContext
from src.application.runtime_errors import RuntimeErrorBoundary
from src.domain.recharge import recharge_eligible
from src.domain.values import BlackoutKind, PhysicalObservation


class InvalidObservationBoundary(RuntimeErrorBoundary):
    """A physical observation cannot enter the safety calculation."""

    def __init__(
        self,
        error: RuntimeErrorBoundary,
        *,
        observation: PhysicalObservation,
        physical_kind: BlackoutKind,
    ) -> None:
        super().__init__(str(error))
        self.observation = observation
        self.physical_kind = physical_kind


def normalize_invalid(
    error: InvalidObservationBoundary,
) -> tuple[PhysicalObservation, BlackoutKind]:
    """Keep status evidence while removing values unsafe for the archive."""
    observation = error.observation
    voltage, load = observation.battery_voltage_v, observation.load_percent
    observation = replace(
        observation,
        battery_voltage_v=voltage
        if voltage is not None and math.isfinite(voltage) and voltage > 0
        else None,
        load_percent=load
        if load is not None and math.isfinite(load) and 0 <= load <= 100
        else None,
    )
    kind = error.physical_kind
    return observation, BlackoutKind.BLACKOUT_REAL if kind == BlackoutKind.BLACKOUT_TEST else kind


@dataclass(frozen=True, slots=True)
class Valid:
    generation: int
    context: PollPublicationContext


@dataclass(frozen=True, slots=True)
class Invalid:
    generation: int
    error: InvalidObservationBoundary


@dataclass(frozen=True, slots=True)
class Missing:
    generation: int
    error: BaseException


Acquisition = Valid | Invalid | Missing


class SamplerHandoff:
    """Capture every reading while retaining only the latest publication job."""

    def __init__(
        self,
        acquire: Callable[[], Acquisition],
        running: Callable[[], bool],
        clocks: tuple[Callable[[], float], Callable[[float], None]],
        interval: float,
        lock,
    ) -> None:
        self._acquire = acquire
        self._running = running
        self._clock, self._sleep = clocks
        self._interval = interval
        self._lock = lock
        self._pending: Acquisition | None = None
        self._invalid: InvalidObservationBoundary | None = None
        self._interrupted = False
        self._interruption: PhysicalObservation | None = None
        self._recharge_boundary = False
        self._wake = threading.Event()
        self._error: BaseException | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="ups-sampler")
        self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def join(self) -> None:
        if self._thread is not None:
            self._thread.join()

    def wait(self) -> None:
        self._wake.wait(self._interval)
        if self._error is not None:
            raise self._error

    @property
    def pending(self) -> Acquisition | None:
        with self._lock:
            return self._pending

    def take(self) -> tuple[Acquisition | None, bool, PhysicalObservation | None, bool]:
        with self._lock:
            item, self._pending = self._pending, None
            interrupted, self._interrupted = self._interrupted, False
            observation, self._interruption = self._interruption, None
            boundary, self._recharge_boundary = self._recharge_boundary, False
            self._invalid = None
            self._wake.clear()
        return item, interrupted, observation, boundary

    def _run(self) -> None:
        try:
            self._sample()
        except BaseException as error:
            self._error = error
            self._wake.set()

    def _sample(self) -> None:
        deadline = self._clock()
        while self._running():
            item = self._acquire()
            with self._lock:
                if not self._running():
                    break
                self._offer(item)
            deadline += self._interval
            delay = deadline - self._clock()
            if delay > 0:
                self._sleep(delay)
            else:
                deadline = self._clock()

    def _offer(self, item: Acquisition) -> None:
        if isinstance(item, Invalid):
            self._invalid = item.error
        if not isinstance(item, Valid):
            self._interrupted = True
            if isinstance(item, Invalid) and {"OB", "CAL"} & set(
                item.error.observation.raw_status.split()
            ):
                self._interruption = item.error.observation
            if isinstance(item, Missing) and self._invalid is not None:
                item = Invalid(item.generation, self._invalid)
        else:
            self._invalid = None
        if isinstance(self._pending, Valid) and not recharge_eligible(
            self._pending.context.observation
        ):
            self._recharge_boundary = True
        self._pending = item
        self._wake.set()
