"""Determine whether recent activity permits another self-test."""

from datetime import datetime, timedelta


def cooldown_elapsed(now: datetime, latest_activity: datetime | None) -> bool:
    return latest_activity is None or latest_activity < now - timedelta(days=14)
