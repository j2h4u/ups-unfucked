"""Replay and provenance helpers for battery model feedback."""

from collections.abc import Mapping, Sequence
from datetime import datetime

from src.domain.time import utc_second


def closed_episodes(
    records: Sequence[Mapping[str, object]],
) -> tuple[tuple[dict[str, object], ...], ...]:
    completed: list[tuple[dict[str, object], ...]] = []
    active: list[dict[str, object]] | None = None
    for record in records:
        flags = str(record.get("status", "")).split()
        if "OB" in flags or "CAL" in flags:
            active = active or []
            active.append(dict(record))
        elif active is not None and "OL" in flags:
            active.append(dict(record))
            completed.append(tuple(active))
            active = None
    return tuple(completed)


def event_start(records: Sequence[Mapping[str, object]]) -> str | None:
    for record in records:
        flags = str(record.get("status", "")).split()
        at = record.get("at")
        if ("OB" in flags or "CAL" in flags) and isinstance(at, str):
            return at
    return None


def ambiguous_attempt(
    event_at: str, attempts: Sequence[str], records: Sequence[Mapping[str, object]], window_s: float
) -> bool:
    earlier = [at for at in attempts if at <= event_at]
    if not earlier:
        return False
    attempt = max(earlier)
    event_time = datetime.fromisoformat(event_at.replace("Z", "+00:00"))
    attempt_time = datetime.fromisoformat(attempt.replace("Z", "+00:00"))
    if (event_time - attempt_time).total_seconds() <= window_s:
        return True
    return not any(
        isinstance(row.get("at"), str)
        and attempt < utc_second(str(row["at"])) < event_at
        and "OL" in str(row.get("status", "")).split()
        and not {"OB", "CAL"}.intersection(str(row.get("status", "")).split())
        for row in records
    )
