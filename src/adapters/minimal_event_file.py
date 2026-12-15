"""The deliberately tiny telemetry wire format.

``telemetry.jsonl`` is an append-only stream of UPS samples.  A sample
is the complete wire record; lifecycle markers, IDs, learning state and
sidecars do not belong in this file.  Event boundaries are reconstructed by
the application adapter from the status/time sequence.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TypedDict

from src.adapters.jsonl_errors import (
    EventCorruptionError,
    EventPathError,
    EventValidationError,
    UncertainTelemetryAppend,
)

TELEMETRY_FILENAME = "telemetry.jsonl"
logger = logging.getLogger(__name__)
SAMPLE_FIELDS = frozenset(
    {"at", "battery_v", "battery_pct", "runtime_s", "load_pct", "input_v", "output_v", "status"}
)


class TelemetrySample(TypedDict):
    """One physical UPS observation persisted in ``telemetry.jsonl``.

    Numeric fields preserve the precision reported by NUT.  Missing sensor
    values are JSON ``null``; no field is derived by this wire schema.
    """

    at: str
    battery_v: float | None
    battery_pct: float | None
    runtime_s: float | None
    load_pct: float | None
    input_v: float | None
    output_v: float | None
    status: str


@dataclass(frozen=True, slots=True)
class MinimalEvent:
    """Validated stream contents (the name is retained for port compatibility)."""

    path: Path
    records: tuple[TelemetrySample, ...]


def sample(at: str, battery_v: float | None, *fields: Any, **named: Any) -> TelemetrySample:
    """Build the fixed eight-field ordinary sample record.

    Every encoded record has the new exact schema, including null values for
    metrics unavailable from a particular NUT driver.  The compact variadic
    boundary keeps the public helper below the repository's argument-count
    limit while accepting the natural six positional metrics or keywords.
    """
    if fields and named:
        raise TypeError("sample metrics must be positional or keyword arguments")
    if fields:
        if len(fields) != 6:
            raise TypeError("sample requires six metrics after battery_v")
        battery_pct, runtime_s, load_pct, input_v, output_v, status = fields
    else:
        expected = {"battery_pct", "runtime_s", "load_pct", "input_v", "output_v", "status"}
        if set(named) != expected:
            raise TypeError("sample keyword metrics are incomplete")
        battery_pct = named["battery_pct"]
        runtime_s = named["runtime_s"]
        load_pct = named["load_pct"]
        input_v = named["input_v"]
        output_v = named["output_v"]
        status = named["status"]
    value = TelemetrySample(
        at=_utc_text(at),
        battery_v=battery_v,
        battery_pct=battery_pct,
        runtime_s=runtime_s,
        load_pct=load_pct,
        input_v=input_v,
        output_v=output_v,
        status=status,
    )
    _validate_sample(value)
    return value


def encode(record: Mapping[str, Any]) -> bytes:
    _validate_sample(record)
    return (
        json.dumps(record, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode(
            "utf-8"
        )
        + b"\n"
    )


def append(path: Path, record: Mapping[str, Any]) -> None:
    append_many(path, (record,))


def append_many(path: Path, records: Iterable[Mapping[str, Any]]) -> None:
    data = b"".join(encode(record) for record in records)
    if path.name != TELEMETRY_FILENAME:
        raise EventPathError(f"telemetry must be stored as {TELEMETRY_FILENAME}")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags, 0o600)
    try:
        start = os.lseek(fd, 0, os.SEEK_END)
        if start:
            os.lseek(fd, -1, os.SEEK_END)
            if os.read(fd, 1) != b"\n":
                raise EventCorruptionError("telemetry has a torn tail")
        try:
            _write_all(fd, data)
            os.fsync(fd)
        except OSError:
            try:
                os.ftruncate(fd, start)
                os.fsync(fd)
            except OSError as error:
                raise UncertainTelemetryAppend(
                    f"telemetry append rollback uncertain: {error}"
                ) from error
            raise
    finally:
        try:
            os.close(fd)
        except OSError as error:
            raise UncertainTelemetryAppend(f"telemetry close outcome uncertain: {error}") from error


def read(path: Path) -> MinimalEvent:
    if path.name != TELEMETRY_FILENAME:
        raise EventCorruptionError(f"invalid telemetry filename: {path.name}")
    try:
        lines = path.read_bytes().splitlines(keepends=True)
    except OSError as exc:
        raise EventCorruptionError(f"cannot read telemetry: {path}") from exc
    records: list[TelemetrySample] = []
    for line in lines:
        if not line.endswith(b"\n"):
            raise EventCorruptionError("telemetry has a torn tail")
        try:
            value = json.loads(line[:-1])
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise EventCorruptionError("telemetry contains invalid JSON") from exc
        if not isinstance(value, dict):
            raise EventCorruptionError("telemetry record is not an object")
        try:
            _validate_sample(value)
        except EventValidationError as exc:
            raise EventCorruptionError(f"invalid telemetry sample: {exc}") from exc
        records.append(TelemetrySample(**value))
    return MinimalEvent(path, tuple(records))


def recover_tail(path: Path) -> None:
    """Preserve an incomplete final record before restoring line boundaries."""
    if not path.exists():
        return
    with path.open("rb") as stream:
        stream.seek(0, os.SEEK_END)
        if not stream.tell():
            return
        stream.seek(-1, os.SEEK_END)
        if stream.read(1) == b"\n":
            return
    data = path.read_bytes()
    start = data.rfind(b"\n") + 1
    tail = data[start:]
    try:
        value = json.loads(tail)
        if not isinstance(value, dict):
            raise EventValidationError("telemetry record is not an object")
        _validate_sample(value)
    except (UnicodeDecodeError, json.JSONDecodeError, EventValidationError):
        fd, quarantine = tempfile.mkstemp(prefix="telemetry-torn-", suffix=".bin", dir=path.parent)
        try:
            _write_all(fd, tail)
            os.fsync(fd)
        finally:
            os.close(fd)
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
        with path.open("r+b") as stream:
            stream.truncate(start)
            stream.flush()
            os.fsync(stream.fileno())
        logger.warning("Incomplete telemetry assessment: invalid tail preserved at %s", quarantine)
    else:
        with path.open("ab") as stream:
            stream.write(b"\n")
            stream.flush()
            os.fsync(stream.fileno())


def _validate_sample(value: Mapping[str, Any]) -> None:
    if set(value) != SAMPLE_FIELDS:
        raise EventValidationError(
            "sample fields must be at,battery_v,battery_pct,runtime_s,load_pct,input_v,output_v,status"
        )
    _validate_timestamp(value["at"])
    for field in ("battery_v", "battery_pct", "runtime_s", "load_pct", "input_v", "output_v"):
        number = value[field]
        if number is not None and (
            isinstance(number, bool) or not isinstance(number, (int, float))
        ):
            raise EventValidationError(f"sample {field} must be a number or null")
    if not isinstance(value["status"], str) or not value["status"]:
        raise EventValidationError("sample status must be a non-empty string")


def _validate_timestamp(value: Any) -> None:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise EventValidationError("timestamp must be UTC with Z suffix")
    try:
        moment = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise EventValidationError("timestamp is not ISO-8601") from exc
    if moment.tzinfo != timezone.utc:
        raise EventValidationError("timestamp must be UTC")


def _utc_text(value: str) -> str:
    _validate_timestamp(value)
    moment = datetime.fromisoformat(value[:-1] + "+00:00").astimezone(timezone.utc)
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def _write_all(fd: int, data: bytes) -> None:
    """Write a complete JSONL record even when the syscall is short."""
    offset = 0
    while offset < len(data):
        written = os.write(fd, data[offset:])
        if written <= 0:
            raise OSError("telemetry write made no progress")
        offset += written
