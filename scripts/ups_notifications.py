#!/usr/bin/python3
"""Dispatch UPS alerts using the existing Dagster notification sender."""

import fcntl
import hashlib
import importlib
import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

STATE_DIR = Path.home() / ".local/state/ups-battery-monitor"
RTC_RESULT = Path("/var/lib/ups-battery-monitor/rtc-result.json")
BOOT_ID = Path("/proc/sys/kernel/random/boot_id")
CONFIG = Path("/srv/dagster/secrets/hermes_notifications.json")


def _key(value: str) -> str:
    return "ups-" + hashlib.sha256(value.encode()).hexdigest()


def _reserve(event: str, identity: str) -> bool:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (STATE_DIR / "notifications.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state_path = STATE_DIR / "notifications.json"
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            state = {}
        if not isinstance(state, dict):
            raise ValueError("notification state is not an object")
        boot = BOOT_ID.read_text(encoding="ascii").strip()
        if state.get("current_boot") != boot:
            state.pop("loss", None)
            state["current_boot"] = boot
        if event == "recovery":
            state.pop("loss", None)
            reserved = False
        elif event == "loss":
            reserved = "loss" not in state
            if reserved:
                state["loss"] = identity
        else:
            reserved = state.get(event) != identity
            if reserved:
                state[event] = identity
        temporary = state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state), encoding="utf-8")
        os.replace(temporary, state_path)
        return reserved


def _start(event: str, identity: str, message: str) -> None:
    if _reserve(event, identity):
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "send", event, identity, message],
            start_new_session=True,
        )


def observe(event: str) -> bool:
    """Record a journal transition without waiting for network delivery."""
    if os.environ.get("UPS_NOTIFICATIONS") != "1":
        return True
    try:
        if event == "recovery":
            _reserve(event, "")
        elif event == "loss":
            _start(event, uuid.uuid4().hex, "Потеряна связь с ИБП.")
        return True
    except (OSError, ValueError):
        print("UPS notification state unavailable", file=sys.stderr, flush=True)
        return False


def _status() -> str:
    try:
        result = subprocess.run(
            ["/usr/bin/upsc", "cyberpower@localhost", "ups.status"],
            capture_output=True,
            text=True,
            check=True,
            timeout=3,
        )
        return result.stdout.strip() or "недоступно"
    except (OSError, subprocess.SubprocessError):
        return "недоступно"


def result_event() -> None:
    try:
        record = json.loads(RTC_RESULT.read_text(encoding="utf-8"))
        boot = BOOT_ID.read_text(encoding="ascii").strip()
        old_boot, attempt, outcome = record["boot_id"], record["attempted_at"], record["result"]
        if record["reason"] != "telemetry_loss" or not all(
            isinstance(value, str) and value for value in (boot, old_boot, attempt, outcome)
        ):
            return
        identity = f"{old_boot}:{attempt}"
        if old_boot != boot:
            if _reserve("boot", identity):
                _send("boot", identity, "")
        else:
            wake = record.get("wake_at")
            rtc = (
                f"установлен на {wake}"
                if outcome == "armed" and wake
                else f"не установлен ({outcome})"
            )
            if _reserve("shutdown", identity):
                _send(
                    "shutdown",
                    identity,
                    f"Аварийное выключение. RTC {rtc}; время попытки: {attempt}.",
                )
    except FileNotFoundError:
        return
    except Exception:
        print("UPS RTC notification unavailable", file=sys.stderr, flush=True)


def _send(event: str, identity: str, message: str) -> None:
    sender = importlib.import_module("dagster_voicenotes.notifications").build_notification_sender
    titles = {
        "loss": "ИБП: потеря связи",
        "shutdown": "ИБП: аварийное выключение",
        "boot": "ИБП: сервер запущен",
    }
    if event == "boot":
        message = f"Текущее состояние ИБП: {_status()}."
    sender(CONFIG)(
        {
            "title": titles[event],
            "message": message,
            "source": "ups",
            "severity": "error",
            "request_id": _key(event + identity),
        }
    )


if __name__ == "__main__":
    if len(sys.argv) == 5 and sys.argv[1] == "send":
        _send(*sys.argv[2:])
    elif sys.argv[1:] == ["result"]:
        result_event()
