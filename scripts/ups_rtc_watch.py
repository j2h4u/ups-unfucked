#!/usr/bin/python3
"""Arm one RTC wake after a NUT telemetry-loss shutdown, never on other events."""

import json
import os
import select
import stat
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

STATE = Path("/var/lib/ups-battery-monitor")
VIRTUAL = Path("/run/ups-battery-monitor/ups-virtual.dev")
WAKE = Path("/sys/class/rtc/rtc0/wakealarm")
BOOT = Path("/proc/sys/kernel/random/boot_id")
MESSAGE = "Executing automatic power-fail shutdown"


def _sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _utc(timestamp):
    return datetime.fromtimestamp(timestamp, UTC).isoformat()


def is_shutdown(record, boot_id, monotonic):
    return (
        record.get("_SYSTEMD_UNIT") == "nut-monitor.service"
        and record.get("_COMM") == "upsmon"
        and record.get("_EXE") == "/usr/lib/nut/upsmon"
        and record.get("MESSAGE") == MESSAGE
        and record.get("_BOOT_ID") == boot_id.replace("-", "")
        and 0 <= monotonic - int(record.get("__MONOTONIC_TIMESTAMP", "-1")) / 1e6 <= 10
    )


def read_publication(path, now, max_age):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or not 0 <= info.st_size <= 65536:
                return []
            if not 0 <= now - info.st_mtime <= max_age:
                return []
            data = os.read(fd, 65537)
            if len(data) > 65536:
                return []
            return data.decode("utf-8").splitlines()
        finally:
            os.close(fd)
    except (OSError, UnicodeError):
        return []


def telemetry_loss(path, now):
    lines = read_publication(path, now, 20)
    return (
        lines.count("ups.safety.lb_source: telemetry_loss") == 1
        and lines.count("ups.status: OB DISCHRG LB") == 1
    )


def publish_result(state, record):
    fd, name = tempfile.mkstemp(prefix=".rtc-result-", dir=state)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(record, stream)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), 0o640)
            os.fsync(stream.fileno())
        os.replace(temporary, state / "rtc-result.json")
    finally:
        temporary.unlink(missing_ok=True)
    _sync_directory(state)
    print("UPS_RTC_RESULT " + json.dumps(record), flush=True)


def attempt(state, wake, boot_id, now):
    marker = state / "rtc-attempted"
    try:
        fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return None
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(boot_id + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    _sync_directory(state)
    wake_at = int(now) + 600
    record = {
        "boot_id": boot_id,
        "reason": "telemetry_loss",
        "attempted_at": _utc(now),
        "wake_at": _utc(wake_at),
        "result": "error",
    }
    try:
        if wake.read_text(encoding="ascii").strip():
            record["result"] = "occupied"
        else:
            wake.write_text(str(wake_at), encoding="ascii")
            if wake.read_text(encoding="ascii").strip() == str(wake_at):
                record["result"] = "armed"
    except OSError:
        pass
    publish_result(state, record)
    return record


def recover(state, virtual, now, boot_id):
    marker = state / "rtc-attempted"
    if not marker.exists():
        return
    try:
        attempted_boot = marker.read_text(encoding="ascii").strip()
        if UUID(attempted_boot) == UUID(boot_id):
            return
        lines = read_publication(virtual, now, 5)
        raw = [
            line.removeprefix("ups.raw.status: ")
            for line in lines
            if line.startswith("ups.raw.status: ")
        ]
        if not (len(raw) == 1 and online(raw[0]) and "ups.safety.freshness: fresh" in lines):
            return
        read = subprocess.run(
            ["/usr/bin/upsc", "cyberpower@localhost", "ups.status"],
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        )
        if not online(read.stdout):
            return
        marker.unlink()
        _sync_directory(state)
    except (UnicodeError, ValueError):
        print("UPS RTC invalid attempt marker", flush=True)
    except (OSError, subprocess.SubprocessError):
        return


def online(status):
    tokens = set(status.split())
    return "OL" in tokens and not tokens.intersection({"OB", "CAL"})


def report_boot(state, boot_id):
    try:
        if not (state / "rtc-attempted").exists():
            return
        record = json.loads((state / "rtc-result.json").read_text(encoding="utf-8"))
        if record["boot_id"] != boot_id:
            boot_time = time.time() - time.clock_gettime(time.CLOCK_BOOTTIME)
            print(
                "UPS_RTC_BOOT "
                + json.dumps(
                    {
                        "boot_id": boot_id,
                        "boot_at": _utc(boot_time),
                        "planned_wake_at": record["wake_at"],
                        "result": record["result"],
                    }
                ),
                flush=True,
            )
    except (OSError, ValueError, KeyError, TypeError):
        pass


def main():
    STATE.mkdir(mode=0o750, parents=True, exist_ok=True)
    boot_id = BOOT.read_text(encoding="ascii").strip()
    report_boot(STATE, boot_id)
    with subprocess.Popen(
        [
            "/usr/bin/journalctl",
            "-q",
            "-b",
            "-f",
            "-n",
            "0",
            "-o",
            "json",
            "_SYSTEMD_UNIT=nut-monitor.service",
            "_COMM=upsmon",
        ],
        stdout=subprocess.PIPE,
        bufsize=0,
    ) as process:
        assert process.stdout is not None
        pending = b""
        deadline = time.monotonic() + 10
        while process.poll() is None:
            remaining = max(0, deadline - time.monotonic())
            ready, _, _ = select.select([process.stdout], [], [], remaining)
            if time.monotonic() >= deadline:
                recover(STATE, VIRTUAL, time.time(), boot_id)
                deadline = time.monotonic() + 10
            if not ready:
                continue
            try:
                pending += os.read(process.stdout.fileno(), 65536)
            except OSError as error:
                print(f"UPS RTC watcher error: {error}", flush=True)
                continue
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                try:
                    record = json.loads(line)
                    if not isinstance(record, dict):
                        raise ValueError("journal record is not an object")
                    now = time.time()
                    if is_shutdown(record, boot_id, time.monotonic()) and telemetry_loss(
                        VIRTUAL, now
                    ):
                        attempt(STATE, WAKE, boot_id, now)
                except (OSError, ValueError, TypeError) as error:
                    print(f"UPS RTC watcher error: {error}", flush=True)
    return process.returncode or 1


if __name__ == "__main__":
    raise SystemExit(main())
