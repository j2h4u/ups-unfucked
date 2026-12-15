"""Shared eligibility for recharge ETA evidence."""

import math

from src.domain.values import PhysicalObservation, TrackingEvidence


def recharge_eligible(observation: PhysicalObservation | TrackingEvidence) -> bool:
    status = set(observation.raw_status.split())
    pct, voltage, load = (
        observation.battery_pct,
        observation.battery_voltage_v,
        observation.load_percent,
    )
    valid_pct = pct is not None and math.isfinite(pct) and 0 <= pct < 100
    valid_voltage = voltage is not None and math.isfinite(voltage) and voltage > 0
    valid_load = load is not None and math.isfinite(load) and 0 <= load <= 100
    return (
        {"OL", "CHRG"} <= status
        and not status.intersection({"OB", "CAL"})
        and valid_pct
        and valid_voltage
        and valid_load
    )
