"""Small immutable values shared by the live safety and model-load paths."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from src.battery_math.lut import FrozenLut

MIN_IR_K = 0.005
MAX_IR_K = 0.040
PRE_DISCHARGE_WINDOW_SECONDS = 30


class BlackoutKind(StrEnum):
    ONLINE = "online"
    BLACKOUT_REAL = "blackout_real"
    BLACKOUT_TEST = "blackout_test"
    UNKNOWN = "unknown"


def status_flags(status: object) -> frozenset[str]:
    """Interpret physical status tokens without assigning event continuity."""
    return frozenset(str(status).split())


def confirmed_outage(status: object, input_v: object) -> bool:
    """Only hard on-battery evidence establishes an outage in recovered raw data."""
    return "OB" in status_flags(status) and input_v == 0


@dataclass(frozen=True, slots=True)
class PhysicalObservation:
    monotonic_ns: int
    wall_time_utc: datetime
    raw_status: str
    battery_voltage_v: float | None
    load_percent: float | None
    input_voltage_v: float | None
    battery_pct: float | None = None
    runtime_s: float | None = None
    output_v: float | None = None
    acquisition_start_ns: int | None = None


@dataclass(frozen=True, slots=True)
class TrackingEvidence:
    """Archived physical readings without a process-local clock."""

    wall_time_utc: datetime
    raw_status: str
    battery_voltage_v: float | None
    load_percent: float | None
    input_voltage_v: float | None
    battery_pct: float | None
    runtime_s: float | None
    output_v: float | None
    timestamp: str


@dataclass(frozen=True, slots=True)
class FrozenModelSnapshot:
    rated_capacity_ah: float
    nominal_voltage_v: float
    nominal_power_watts: float
    peukert_exponent: float
    ir_k_v_per_pp: float
    ir_reference_load_percent: float
    lut: FrozenLut
