"""Interpret durable model feedback receipts."""

from collections.abc import Mapping
from typing import Any

from src.domain.time import utc_second

IR_FIELD = "physics.ir_compensation.k_volts_per_percent"


def ir_update_cutoff(record: Mapping[str, Any]) -> str | None:
    changes = record.get("changes")
    if not isinstance(changes, Mapping) or not changes:
        raise ValueError("model update changes must be a non-empty object")
    if IR_FIELD not in changes:
        return None
    evidence_at = record.get("evidence_at")
    if not isinstance(evidence_at, str):
        raise ValueError("IR model update evidence timestamp is missing")
    return utc_second(evidence_at)
