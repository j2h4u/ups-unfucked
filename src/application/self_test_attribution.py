"""Own single-use command evidence and physical battery episode transitions."""

from enum import StrEnum

from src.application.feedback import QUICK_SELF_TEST_ATTRIBUTION_WINDOW_S
from src.domain.lifecycle import classify_physical_observation
from src.domain.values import BlackoutKind, PhysicalObservation


class AttributionState(StrEnum):
    EMPTY = "empty"
    PENDING = "pending"
    REAL = "real"
    TEST = "test"


class SelfTestAttribution:
    def __init__(self) -> None:
        self.state = AttributionState.EMPTY
        self.completed = 0.0

    def success(self, completed: float) -> None:
        self.state = AttributionState.PENDING
        self.completed = completed

    def discontinuity(self) -> None:
        if self.state == AttributionState.TEST:
            self.state = AttributionState.REAL
        elif self.state == AttributionState.PENDING:
            self.state = AttributionState.EMPTY

    def observe(self, observation: PhysicalObservation) -> tuple[BlackoutKind, bool]:
        flags = frozenset(observation.raw_status.split())
        if {"OB", "CAL"} & flags:
            self._battery(observation, flags)
            kind = (
                BlackoutKind.BLACKOUT_TEST
                if self.state == AttributionState.TEST
                else BlackoutKind.BLACKOUT_REAL
            )
            return classify_physical_observation(observation, attributed_kind=kind), True
        if "OL" in flags:
            if self.state in {AttributionState.REAL, AttributionState.TEST}:
                self.state = AttributionState.EMPTY
            elif (
                self.state == AttributionState.PENDING
                and observation.monotonic_ns / 1e9
                > self.completed + QUICK_SELF_TEST_ATTRIBUTION_WINDOW_S
            ):
                self.state = AttributionState.EMPTY
            return BlackoutKind.ONLINE, False
        self.discontinuity()
        return BlackoutKind.UNKNOWN, True

    def _battery(self, observation: PhysicalObservation, flags: frozenset[str]) -> None:
        if "OB" in flags and (
            observation.input_voltage_v is None or observation.input_voltage_v <= 0
        ):
            self.state = AttributionState.REAL
        elif self.state in {AttributionState.EMPTY, AttributionState.PENDING}:
            started = observation.acquisition_start_ns
            acquired = (observation.monotonic_ns if started is None else started) / 1e9
            attributed = (
                self.state == AttributionState.PENDING
                and "CAL" in flags
                and self.completed <= acquired
                and observation.monotonic_ns / 1e9
                <= self.completed + QUICK_SELF_TEST_ATTRIBUTION_WINDOW_S
            )
            self.state = AttributionState.TEST if attributed else AttributionState.REAL
