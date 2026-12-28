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
from typing import Iterable, Iterator, NamedTuple

if __package__:
    from .ups_notifications import observe
    from .ups_rtc_watch import VIRTUAL, read_publication
    from .ups_usb_snapshot import snapshot
else:
    from ups_notifications import observe
    from ups_rtc_watch import VIRTUAL, read_publication
    from ups_usb_snapshot import snapshot

STARTUP_GRACE_S = 120
LOSS_DELAY_S = 15


class BootLoss(NamedTuple):
    since: float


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


def watch(lines: Iterable[str | None | BootLoss]) -> None:
    unavailable = False
    release_pending = False
    loss_at = None
    for line in lines:
        event = "loss" if isinstance(line, BootLoss) else edge(line)
        if event == "recovery":
            loss_at = None
        if (
            release_pending
            and (line is None or event == "loss")
            and observe("recovery") is not False
        ):
            release_pending = False
        if event == "loss" and not unavailable:
            unavailable = True
            loss_at = line.since if isinstance(line, BootLoss) else time.monotonic()
            emit("loss", include_snapshot=True)
        elif event == "recovery":
            release_pending = observe("recovery") is False
            if unavailable:
                unavailable = False
                emit("recovery")
        if (
            line is None
            and loss_at is not None
            and not release_pending
            and time.monotonic() - loss_at >= LOSS_DELAY_S
        ):
            observe("loss")
            loss_at = None


def publication_version():
    try:
        info = VIRTUAL.stat()
        return info.st_ino, info.st_mtime_ns
    except OSError:
        return None


def monitored_lines(lines: Iterator[str | None]):
    # journalctl follows new entries only: readiness may predate this watcher.
    ready = False
    unavailable = False
    loss_version = None
    started = time.monotonic()
    for line in lines:
        if line is None:
            expired = time.clock_gettime(time.CLOCK_BOOTTIME) >= STARTUP_GRACE_S
            publication = read_publication(VIRTUAL, time.time(), 5)
            fresh = "ups.safety.freshness: fresh" in publication
            if fresh and (not ready or (unavailable and publication_version() != loss_version)):
                ready = True
                unavailable = False
                yield "UPS_POLL_EDGE=recovery"
            if not fresh and (ready or expired) and not unavailable:
                unavailable = True
                loss_version = None
                yield BootLoss(started) if not ready else "UPS_POLL_EDGE=loss"
        event = edge(line)
        if event == "recovery":
            ready = True
            unavailable = False
        elif event == "loss" and ready:
            unavailable = True
            loss_version = publication_version()
        if ready or event != "loss":
            yield line


def journal_lines(stream):
    pending = b""
    deadline = time.monotonic()
    reread = False
    while True:
        ready, _, _ = select.select([stream], [], [], max(0, deadline - time.monotonic()))
        if ready:
            chunk = os.read(stream.fileno(), 65536)
            if not chunk:
                return
            pending += chunk
            before_delivery = time.monotonic()
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                yield line.decode("utf-8", errors="replace")
            # Read buffered recovery after slow delivery, but still tick under noisy traffic.
            if time.monotonic() - before_delivery >= 1 and not reread:
                reread = True
                continue
        reread = False
        if time.monotonic() >= deadline:
            deadline = time.monotonic() + 1
            yield None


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
        watch(monitored_lines(journal_lines(process.stdout)))
    return process.returncode or 0


if __name__ == "__main__":
    raise SystemExit(main())
