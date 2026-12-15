"""Translate the durable telemetry schema to physical evidence and back."""

import math
from collections.abc import Mapping
from datetime import datetime, timezone

from src.domain.values import TrackingEvidence


def evidence_row(observation: TrackingEvidence) -> dict[str, object]:
    return {
        "at": observation.timestamp,
        "battery_v": observation.battery_voltage_v,
        "battery_pct": observation.battery_pct,
        "runtime_s": observation.runtime_s,
        "load_pct": observation.load_percent,
        "input_v": observation.input_voltage_v,
        "output_v": observation.output_v,
        "status": observation.raw_status,
    }


def evidence_from_row(row: Mapping[str, object]) -> TrackingEvidence:
    timestamp = str(row["at"])
    moment = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError("telemetry timestamp must include a timezone")
    return TrackingEvidence(
        wall_time_utc=moment.astimezone(timezone.utc),
        raw_status=str(row["status"]),
        battery_voltage_v=_number(row.get("battery_v")),
        load_percent=_number(row.get("load_pct")),
        input_voltage_v=_number(row.get("input_v")),
        battery_pct=_number(row.get("battery_pct")),
        runtime_s=_number(row.get("runtime_s")),
        output_v=_number(row.get("output_v")),
        timestamp=timestamp,
    )


def _number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return value
    return None
