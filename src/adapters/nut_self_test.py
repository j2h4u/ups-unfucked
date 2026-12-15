"""NUT quick-test command and its credential source."""

import logging
import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger("ups-battery-monitor")
NUT_COMMAND_CONFIG_PATH = Path("/etc/nut/upsmon.conf")


def supports_endpoint(name: str, host: str, port: int) -> bool:
    return (name, host, port) == ("cyberpower", "localhost", 3493)


def run_quick_self_test(allowed: Callable[[], bool]) -> None:
    username, password = read_credentials()
    if not allowed():
        raise RuntimeError("NUT command became stale")
    try:
        result = subprocess.run(
            [
                "upscmd",
                "-u",
                username,
                "-p",
                password,
                "cyberpower@localhost",
                "test.battery.start.quick",
            ],
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError("NUT command could not be started") from error
    if result.returncode != 0:
        raise RuntimeError("NUT command returned an error")
    logger.info("Quick UPS self-test started")


def read_credentials() -> tuple[str, str]:
    try:
        lines = NUT_COMMAND_CONFIG_PATH.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as error:
        raise RuntimeError("NUT command credentials are unavailable") from error
    for line in lines:
        try:
            fields = shlex.split(line, comments=True)
        except ValueError as error:
            raise RuntimeError("NUT command configuration is malformed") from error
        if not fields or fields[0] != "MONITOR":
            continue
        if len(fields) < 5 or any(not field or "\x00" in field for field in fields[3:5]):
            raise RuntimeError("NUT command credentials are malformed")
        return fields[3], fields[4]
    raise RuntimeError("NUT command credentials are unavailable")
