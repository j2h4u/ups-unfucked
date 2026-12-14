#!/usr/bin/python3
"""Capture USB evidence when the monitor reports a safety-poll outage."""

import argparse
import json
import subprocess
from datetime import UTC, datetime
from typing import Iterable

if __package__:
    from .ups_notifications import observe
    from .ups_usb_snapshot import snapshot
else:
    from ups_notifications import observe
    from ups_usb_snapshot import snapshot


def emit(event: str, *, include_snapshot: bool = False) -> None:
    record: dict[str, object] = {"event": event, "timestamp": datetime.now(UTC).isoformat()}
    if include_snapshot:
        try:
            record["snapshot"] = snapshot()
        except Exception:
            record["snapshot_error"] = True
    print(json.dumps(record), flush=True)


def watch(lines: Iterable[str]) -> None:
    unavailable = False
    for line in lines:
        if "Safety poll recovered" in line or "Safety poll ready" in line:
            observe("recovery")
        if "Safety poll unavailable:" in line and not unavailable:
            unavailable = True
            observe("loss")
            emit("loss", include_snapshot=True)
        elif unavailable and ("Safety poll recovered" in line or "Safety poll ready" in line):
            unavailable = False
            emit("recovery")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", action="store_true", help="capture one manual snapshot")
    args = parser.parse_args()
    if args.snapshot:
        emit("snapshot", include_snapshot=True)
        return 0
    with subprocess.Popen(
        ["journalctl", "-q", "-f", "-n", "0", "-u", "ups-battery-monitor.service", "-o", "cat"],
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        assert process.stdout is not None
        watch(process.stdout)
    return process.returncode or 0


if __name__ == "__main__":
    raise SystemExit(main())
