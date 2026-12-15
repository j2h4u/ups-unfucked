"""
Socket-based NUT (Network UPS Tools) client for reliable UPS telemetry collection.

Implements stateless polling pattern: connect → send → receive → close on each poll
to enable automatic recovery from NUT service restarts.
"""

import logging
import re
import socket
import time
from typing import Protocol

logger = logging.getLogger("ups-battery-monitor")

_NUT_SAFE_NAME = re.compile(r"^[a-zA-Z0-9._-]+$")


class NUTTelemetryPort(Protocol):
    """Read-only NUT contract exposed to the telemetry adapter."""

    def get_ups_vars(self) -> dict[str, float | str]: ...


def _validate_nut_identifier(value: str, label: str) -> None:
    """Validate a NUT protocol identifier (ups_name, var_name, cmd_name).

    Raises ValueError if the identifier contains characters that could
    alter NUT protocol parsing (spaces, quotes, newlines, etc.).
    """
    if not _NUT_SAFE_NAME.match(value):
        raise ValueError(f"Invalid NUT {label}: {value!r} (must match [a-zA-Z0-9._-]+)")


class NUTClient:
    """
    NUT upsd client using raw TCP socket communication.

    Features:
    - Stateless polling (reconnect on each call for automatic recovery)
    - Socket timeout prevents hanging if NUT service crashes
    - Error handling leaves socket failures visible to the read-only caller
    - Returns parsed variables for the read-only telemetry caller
    """

    def __init__(self, host="localhost", port=3493, timeout=2.0, ups_name="cyberpower"):
        """
        Initialize NUT client.

        Args:
            host: NUT upsd hostname or IP (default: localhost)
            port: NUT upsd port (default: 3493)
            timeout: Socket timeout in seconds (prevents hanging, default: 2.0)
            ups_name: UPS device name in NUT (typically 'cyberpower')
        """
        self.host = host
        self.port = port
        self.timeout = timeout
        self.ups_name = ups_name
        _validate_nut_identifier(ups_name, "ups_name")

    @staticmethod
    def _parse_var_line(line):
        """Parse one VAR line into its variable name and value."""
        if not line.startswith("VAR "):
            return None
        words = line.split()
        if len(words) < 3:
            return None
        var_name = words[2]
        parts = line.split('"')
        if len(parts) < 2:
            return None
        raw_value = parts[1]
        try:
            value = float(raw_value)
        except ValueError:
            value = raw_value
        return var_name, value

    @staticmethod
    def _set_remaining_timeout(sock, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise socket.timeout("LIST VAR response deadline exceeded")
        sock.settimeout(remaining)

    _MAX_RECV_BYTES = 64 * 1024  # 64 KB — NUT LIST VAR is typically ~1 KB

    def _recv_until(self, sock, delimiter, deadline):
        """
        Read from socket until delimiter string is found in response.

        Guards against infinite loops: socket timeout covers idle connections,
        wall-clock deadline covers slow-drip data, buffer cap covers runaway responses.

        Args:
            delimiter: String to look for (e.g., 'END LIST VAR cyberpower')

        Returns:
            Decoded response string

        Raises:
            socket.timeout: If wall-clock deadline exceeded or individual recv times out
        """
        buf = b""
        while not self._contains_complete_line(buf, delimiter):
            self._set_remaining_timeout(sock, deadline)
            chunk = sock.recv(4096)
            self._set_remaining_timeout(sock, deadline)
            if not chunk:
                raise ConnectionError("LIST VAR connection closed before END sentinel")
            buf += chunk
            if len(buf) > self._MAX_RECV_BYTES:
                raise ConnectionError(
                    "LIST VAR response too large (>64KB) — possible protocol violation"
                )
        return buf.decode()

    @staticmethod
    def _contains_complete_line(payload: bytes, expected_line: str) -> bool:
        """Match the protocol sentinel as a complete terminated line only."""
        expected = expected_line.encode()
        return any(
            line.rstrip(b"\r\n") == expected and line.endswith((b"\n", b"\r"))
            for line in payload.splitlines(keepends=True)
        )

    def get_ups_vars(self) -> dict[str, float | str]:
        """Fetch and parse one NUT LIST VAR response."""
        deadline = time.monotonic() + self.timeout
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            self._set_remaining_timeout(sock, deadline)
            sock.connect(("127.0.0.1" if self.host == "localhost" else self.host, self.port))
            self._set_remaining_timeout(sock, deadline)
            sock.sendall(f"LIST VAR {self.ups_name}\n".encode())
            raw = self._recv_until(sock, f"END LIST VAR {self.ups_name}", deadline)

            values: dict[str, float | str] = {}
            for line in raw.splitlines():
                parsed = self._parse_var_line(line)
                if parsed is None:
                    continue
                var_name, value = parsed
                values[var_name] = value
            return values
        finally:
            try:
                sock.close()
            except OSError as error:
                logger.debug("Socket close error (ignored): %s", error)
