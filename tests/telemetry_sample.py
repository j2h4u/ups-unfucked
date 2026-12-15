"""Test factory for validated telemetry records."""

from datetime import datetime, timezone
from typing import Any

from src.adapters.minimal_event_file import TelemetrySample, encode


def sample(at: str, battery_v: float | None, *fields: Any, **named: Any) -> TelemetrySample:
    if fields and named:
        raise TypeError("sample metrics must be positional or keyword arguments")
    if fields:
        if len(fields) != 6:
            raise TypeError("sample requires six metrics after battery_v")
        metrics = dict(
            zip(
                ("battery_pct", "runtime_s", "load_pct", "input_v", "output_v", "status"),
                fields,
                strict=True,
            )
        )
    else:
        metrics = named
    value = TelemetrySample(
        at=at,
        battery_v=battery_v,
        battery_pct=metrics["battery_pct"],
        runtime_s=metrics["runtime_s"],
        load_pct=metrics["load_pct"],
        input_v=metrics["input_v"],
        output_v=metrics["output_v"],
        status=metrics["status"],
    )
    encode(value)
    moment = datetime.fromisoformat(at[:-1] + "+00:00").astimezone(timezone.utc)
    value["at"] = moment.isoformat(timespec="seconds").replace("+00:00", "Z")
    return value
