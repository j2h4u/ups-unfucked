"""Canonical Peukert runtime prediction with the safety zero-load cap."""

import math
from dataclasses import dataclass

from src.battery_math.constants import NOMINAL_POWER_WATTS, RATED_CAPACITY_AH


@dataclass(frozen=True, slots=True)
class PeukertParameters:
    """Independent physical inputs for one remaining-runtime prediction."""

    capacity_ah: float = RATED_CAPACITY_AH
    peukert_exponent: float = 1.2
    nominal_voltage: float = 12.0
    nominal_power_watts: float = NOMINAL_POWER_WATTS


DEFAULT_PEUKERT_PARAMETERS = PeukertParameters()


def _runtime_hours(load_percent: float, soc: float, parameters: PeukertParameters) -> float:
    if load_percent <= 0:
        return 24.0
    if soc <= 0:
        return 0.0

    I_rated = parameters.capacity_ah / 20.0
    T_rated = parameters.capacity_ah / I_rated
    log_current = (
        math.log(load_percent)
        - math.log(100.0)
        + math.log(parameters.nominal_power_watts)
        - math.log(parameters.nominal_voltage)
    )
    log_hours = (
        math.log(T_rated)
        + math.log(soc)
        + parameters.peukert_exponent * (math.log(I_rated) - log_current)
    )
    if log_hours >= math.log(24.0):
        return 24.0
    return math.exp(log_hours)


def runtime_minutes(
    soc: float,
    load_percent: float,
    parameters: PeukertParameters = DEFAULT_PEUKERT_PARAMETERS,
) -> float:
    """Pure function: Predict remaining battery runtime in minutes.

    Returns the canonical 24-hour cap if load is zero/negative and 0 if SoC is zero.

    Args:
        soc: State of Charge [0.0, 1.0]
        load_percent: Load [0, 100]%
        parameters: Frozen battery and UPS physics inputs.

    Returns:
        Runtime in minutes at given SoC
    """
    if soc <= 0:
        return 0.0
    if load_percent <= 0:
        return 24.0 * 60.0

    T_hours = _runtime_hours(load_percent, soc, parameters)

    return max(0.0, T_hours * 60)
