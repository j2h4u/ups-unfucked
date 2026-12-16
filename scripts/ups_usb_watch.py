#!/usr/bin/python3
"""Capture USB evidence when the monitor reports a safety-poll outage."""

import argparse
import json
import os
import re
import select
import subprocess
import time
from datetime import UTC, datetime
from typing import Iterable, Iterator

if __package__:
    from .ups_notifications import observe
    from .ups_rtc_watch import VIRTUAL, read_publication
    from .ups_usb_snapshot import snapshot
else:
    from ups_notifications import observe
    from ups_rtc_watch import VIRTUAL, read_publication
    from ups_usb_snapshot import snapshot

STARTUP_GRACE_S = 120


def emit(event: str, *, include_snapshot: bool = False) -> None:
    record: dict[str, object] = {"event": event, "timestamp": datetime.now(UTC).isoformat()}
    if include_snapshot:
        try:
            record["snapshot"] = snapshot()
        except Exception:
            record["snapshot_error"] = True
    print(json.dumps(record), flush=True)


def edge(line: str | None) -> str | None:
    if line is None:
        return None
    marker = re.match(r"(?:[A-Z]+ - )?UPS_POLL_EDGE=(loss|recovery)(?: |$)", line)
    if marker:
        return marker.group(1)
    loss = "Safety poll unavailable:" in line
    recovery = "Safety poll recovered" in line or "Safety poll ready" in line
    if loss == recovery:
        return None
    return "loss" if loss else "recovery"


def watch(lines: Iterable[str | None]) -> None:
    unavailable = False
    release_pending = False
    loss_pending = False
    for line in lines:
        event = edge(line)
        if event == "recovery":
            loss_pending = False
        if (
            release_pending
            and (line is None or event == "loss")
            and observe("recovery") is not False
        ):
            release_pending = False
            if loss_pending:
                observe("loss")
                loss_pending = False
        if event == "loss" and not unavailable:
            unavailable = True
            if release_pending:
                loss_pending = True
            else:
                observe("loss")
            emit("loss", include_snapshot=True)
        elif event == "recovery":
            loss_pending = False
            release_pending = observe("recovery") is False
            if unavailable:
                unavailable = False
                emit("recovery")


def startup_lines(lines: Iterator[str | None]):
    # journalctl follows new entries only: readiness may predate this watcher.
    ready = False
    for line in lines:
        if line is None:
            expired = time.clock_gettime(time.CLOCK_BOOTTIME) >= STARTUP_GRACE_S
            publication = read_publication(VIRTUAL, time.time(), 5)
            fresh = "ups.safety.freshness: fresh" in publication
            if fresh and not ready:
                ready = True
                yield "UPS_POLL_EDGE=recovery"
            if expired:
                if not fresh:
                    yield "UPS_POLL_EDGE=loss"
                yield from lines
                return
        event = edge(line)
        if event == "recovery":
            ready = True
        if ready or event != "loss":
            yield line


def journal_lines(stream):
    pending = b""
    deadline = time.monotonic()
    while True:
        ready, _, _ = select.select([stream], [], [], max(0, deadline - time.monotonic()))
        if time.monotonic() >= deadline:
            remaining = STARTUP_GRACE_S - time.clock_gettime(time.CLOCK_BOOTTIME)
            deadline = time.monotonic() + (min(10, remaining) if remaining > 0 else 10)
            yield None
        if not ready:
            continue
        chunk = os.read(stream.fileno(), 65536)
        if not chunk:
            return
        pending += chunk
        while b"\n" in pending:
            line, pending = pending.split(b"\n", 1)
            yield line.decode("utf-8", errors="replace")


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
        watch(startup_lines(journal_lines(process.stdout)))
    return process.returncode or 0


if __name__ == "__main__":
    raise SystemExit(main())
