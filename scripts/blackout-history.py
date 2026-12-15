#!/usr/bin/env python3
"""Print recorded blackouts and unclassified discharges from UPS history."""

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.adapters.battery_history import canonical_timestamp
from src.adapters.jsonl_errors import EventStoreError
from src.adapters.minimal_event_file import read
from src.domain.values import status_flags


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state_dir", type=Path, nargs="?")
    parser.add_argument("--state-dir", dest="state_option", type=Path)
    ranges = parser.add_mutually_exclusive_group(required=True)
    ranges.add_argument("--day")
    ranges.add_argument("--month")
    ranges.add_argument("--year", type=int)
    ranges.add_argument("--start")
    parser.add_argument("--end")
    return parser


def _utc(value: str) -> datetime:
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return moment.astimezone(timezone.utc)


def _period(arguments: argparse.Namespace) -> tuple[datetime, datetime]:
    if arguments.day:
        start = datetime.strptime(arguments.day, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return start, start + timedelta(days=1)
    if arguments.month:
        start = datetime.strptime(arguments.month, "%Y-%m").replace(tzinfo=timezone.utc, day=1)
        end = (
            start.replace(year=start.year + 1, month=1)
            if start.month == 12
            else start.replace(month=start.month + 1)
        )
        return start, end
    if arguments.year:
        start = datetime(arguments.year, 1, 1, tzinfo=timezone.utc)
        return start, start.replace(year=start.year + 1)
    if not arguments.start or not arguments.end:
        raise ValueError("--start requires --end")
    start, end = _utc(arguments.start), _utc(arguments.end)
    if end <= start:
        raise ValueError("range end must be after start")
    return start, end


def _episodes(
    path: Path,
    start: datetime,
    end: datetime,
    classifications: dict[str, str] | None = None,
) -> tuple[tuple[str, str | None, str], ...]:
    found: list[tuple[str, str | None, str]] = []
    active: str | None = None
    records = read(path).records
    if not records:
        raise ValueError("telemetry journal is empty; history is unavailable")
    for value in records:
        at = str(value["at"])
        flags = status_flags(value["status"])
        if "OB" in flags or "CAL" in flags:
            active = active or at
        elif active is not None and "OL" in flags:
            kind = (classifications or {}).get(canonical_timestamp(active), "unknown")
            if kind != "self_test":
                if start <= _utc(active) < end:
                    found.append((active, at, kind))
            active = None
    if active is not None and start <= _utc(active) < end:
        kind = (classifications or {}).get(canonical_timestamp(active), "unknown")
        if kind != "self_test":
            found.append((active, None, kind))
    return tuple(found)


def _classifications(path: Path) -> dict[str, str]:
    content = path.read_text()
    if content and not content.endswith("\n"):
        raise ValueError("history journal has a torn tail")
    result: dict[str, str] = {}
    for line_number, line in enumerate(content.splitlines(), 1):
        value = json.loads(line)
        if not isinstance(value, dict):
            raise ValueError(f"history line {line_number} is not an object")
        if value.get("kind") in {"blackout", "self_test"}:
            at = value.get("at")
            if not isinstance(at, str):
                raise ValueError(f"history line {line_number} has an invalid timestamp")
            try:
                key = canonical_timestamp(at)
            except (ValueError, OverflowError) as error:
                raise ValueError(f"history line {line_number} has an invalid timestamp") from error
            kind = str(value["kind"])
            if key in result and result[key] != kind:
                raise ValueError(f"history line {line_number} has conflicting classifications")
            result[key] = kind
    return result


def _render(
    start: datetime,
    end: datetime,
    episodes: tuple[tuple[str, str | None, str], ...],
    *,
    history_available: bool = True,
) -> str:
    lines = [
        f"UTC range: [{start.isoformat(timespec='seconds').replace('+00:00', 'Z')}, "
        f"{end.isoformat(timespec='seconds').replace('+00:00', 'Z')})",
        f"Recorded blackouts: {sum(kind == 'blackout' for _, _, kind in episodes)}",
    ]
    lines.extend(
        f"- {loss} {'recorded blackout' if kind == 'blackout' else 'unclassified discharge'}; "
        f"restoration: {restoration or 'not observed'}"
        for loss, restoration, kind in episodes
    )
    if not episodes:
        lines.append("No recorded blackouts or unclassified discharges in range.")
    if not history_available:
        lines.append("Classification history unavailable; discharge origins are unknown.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = _parser()
    arguments = parser.parse_args(argv)
    try:
        state_dir = (
            arguments.state_option
            or arguments.state_dir
            or Path.home() / ".local" / "state" / "ups-battery-monitor"
        )
        start, end = _period(arguments)
        path = state_dir / "telemetry.jsonl"
        history_path = state_dir / "history.jsonl"
        try:
            history = _classifications(history_path)
            history_available = True
        except FileNotFoundError:
            history = {}
            history_available = False
        episodes = _episodes(path, start, end, history)
    except (
        EventStoreError,
        json.JSONDecodeError,
        OSError,
        TypeError,
        ValueError,
        OverflowError,
    ) as error:
        print(f"blackout-history: {error}", file=sys.stderr)
        raise SystemExit(2) from error
    sys.stdout.write(_render(start, end, episodes, history_available=history_available) + "\n")


if __name__ == "__main__":
    main()
