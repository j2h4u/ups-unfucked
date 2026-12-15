"""Small append-only aggregate history derived from raw UPS telemetry."""

from __future__ import annotations

import json
import math
import os
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from typing import Any, NotRequired, TypedDict

from src.domain.time import utc_second
from src.domain.values import PRE_DISCHARGE_WINDOW_SECONDS, BlackoutKind

HISTORY_FILENAME = "history.jsonl"
EARLY_DISCHARGE_RESPONSE_WINDOW_SECONDS = 15


# Compact facts derived from one closed battery episode.  Response voltages
# describe observed behavior, never capacity, resistance, or state of health.
EpisodeHistoryRecord = TypedDict(
    "EpisodeHistoryRecord",
    {
        "kind": str,
        "at": str,
        "duration_s": int,
        "depth_pct": float | None,
        "efc": float | None,
        "load_pct": NotRequired[float],
        "pre_v": NotRequired[float],
        "early_v": NotRequired[float],
        "sag_v": NotRequired[float],
        "min_v": NotRequired[float],
        "min_at_s": NotRequired[int],
        "sag_delta_v": NotRequired[float],
    },
)

# Available measurements from the start of one discharge episode.
ResponseMetrics = TypedDict(
    "ResponseMetrics",
    {
        "load_pct": NotRequired[float],
        "pre_v": NotRequired[float],
        "early_v": NotRequired[float],
        "sag_v": NotRequired[float],
        "min_v": NotRequired[float],
        "min_at_s": NotRequired[int],
    },
)


class BatteryHistory:
    """Write concise aggregate records without changing raw telemetry."""

    def __init__(self, path: Path) -> None:
        if path.name != HISTORY_FILENAME:
            raise ValueError(f"history must be stored as {HISTORY_FILENAME}")
        self._path = path
        self._kind_index: set[tuple[str, str]] | None = None
        self._episodes: list[dict[str, Any]] | None = None

    def recent_self_test_attempt(self, cutoff: datetime) -> bool:
        return any(_parse_timestamp(at) >= cutoff for at in self.self_test_attempts())

    def self_test_attempt(self, at: datetime) -> None:
        self._append({"kind": "self_test_attempt", "at": canonical_timestamp(at.isoformat())})
        directory_fd = os.open(self._path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)

    def self_test_attempts(self) -> tuple[str, ...]:
        if not self._path.exists():
            return ()
        content = self._path.read_text()
        if content and not content.endswith("\n"):
            raise ValueError("incomplete history record")
        attempts = []
        for line in content.splitlines():
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError("history record must be an object")
            if record.get("kind") == "self_test_attempt":
                at = record.get("at")
                if not isinstance(at, str):
                    raise ValueError("self-test attempt timestamp is invalid")
                attempts.append(canonical_timestamp(at))
        return tuple(attempts)

    def episode(
        self,
        records: list[dict[str, Any]],
        *,
        physical_kind: BlackoutKind | str | None = None,
    ) -> None:
        summary = summarize_episode(records, physical_kind=physical_kind)
        if summary is not None:
            if self._episode_at(summary["at"]) is None:
                self._add_sag_delta(summary)
                self._append_indexed(summary)
                assert self._episodes is not None
                self._episodes.append(dict(summary))

    def _add_sag_delta(self, summary: EpisodeHistoryRecord) -> None:
        load = summary.get("load_pct")
        sag = summary.get("sag_v")
        if load is None or sag is None:
            return
        self._ensure_index()
        assert self._episodes is not None
        for previous in reversed(self._episodes):
            if previous.get("kind") != summary["kind"]:
                continue
            previous_load = _finite_float(previous.get("load_pct"))
            previous_sag = _finite_float(previous.get("sag_v"))
            if previous_load is None or previous_sag is None:
                continue
            if abs(previous_load - load) > 5.0:
                continue
            summary["sag_delta_v"] = round(sag - previous_sag, 1)
            return

    def ir_observation(
        self,
        *,
        event_at: str,
        estimate: float,
        evidence_at: str,
        uncertainty: float,
        reason: str,
    ) -> bool:
        """Persist one compact, repeat-safe IR observation."""
        event_key = canonical_timestamp(event_at)
        if self._has_kind("ir_observation", event_key):
            return False
        self._append_indexed(
            {
                "kind": "ir_observation",
                "event_at": event_key,
                "estimate": float(estimate),
                "evidence_at": canonical_timestamp(evidence_at),
                "uncertainty": float(uncertainty),
                "reason": reason,
            }
        )
        assert self._kind_index is not None
        self._kind_index.add(("ir_observation", event_key))
        return True

    def ir_observations(self) -> list[dict[str, Any]]:
        """Return distinct observations newer than the last IR model update."""
        if not self._path.exists():
            return []
        last_update: str | None = None
        rows: list[dict[str, Any]] = []
        for line in self._path.read_text().splitlines():
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError("history record must be an object")
            if record.get("kind") == "model_update":
                cutoff = _ir_update_cutoff(record)
                if cutoff is not None:
                    last_update = max(last_update, cutoff) if last_update else cutoff
            elif record.get("kind") == "ir_observation":
                rows.append(_canonical_observation(record))
        unique: dict[str, dict[str, Any]] = {}
        for row in rows:
            event_at = str(row["event_at"])
            if last_update is None or event_at > last_update:
                unique.setdefault(event_at, row)
        return list(unique.values())

    def upsert_model_update(self, receipt: Mapping[str, Any]) -> bool:
        """Append one model receipt unless its canonical event key is present.

        The model receipt is deliberately a complete history payload.  This
        makes recovery after a successful model rename and a failed history
        append a simple, repeat-safe operation.
        """
        record = _canonical_receipt(receipt)
        if self._has_kind("model_update", record["event_at"]):
            return False
        self._append_indexed(record)
        assert self._kind_index is not None
        self._kind_index.add(("model_update", record["event_at"]))
        return True

    def event_kinds(self) -> dict[str, str]:
        """Return classifications and successful feedback applications by event time."""
        if not self._path.exists():
            return {}
        result: dict[str, str] = {}
        for line in self._path.read_text().splitlines():
            record = json.loads(line)
            if not isinstance(record, dict):
                raise ValueError("history record must be an object")
            kind = record.get("kind")
            event_at = (
                record.get("event_at")
                if kind in {"model_update", "ir_observation"}
                else record.get("at")
            )
            if kind in {"blackout", "self_test", "model_update", "ir_observation"} and isinstance(
                event_at, str
            ):
                result[canonical_timestamp(event_at)] = str(kind)
        return result

    def _has_kind(self, kind: str, event_at: str) -> bool:
        self._ensure_index()
        assert self._kind_index is not None
        return (kind, event_at) in self._kind_index

    def _append_indexed(self, record: Mapping[str, Any]) -> None:
        try:
            self._append(record)
        except (OSError, ValueError):
            self._kind_index = None
            self._episodes = None
            raise

    def _ensure_index(self) -> None:
        if self._kind_index is not None:
            return
        kinds: set[tuple[str, str]] = set()
        episodes: list[dict[str, Any]] = []
        if self._path.exists():
            for line in self._path.read_text().splitlines():
                record = json.loads(line)
                if not isinstance(record, dict):
                    continue
                if record.get("kind") in {"blackout", "self_test"}:
                    episodes.append(record)
                elif record.get("kind") in {"ir_observation", "model_update"}:
                    value = record.get("event_at", record.get("at"))
                    if isinstance(value, str):
                        kinds.add((record["kind"], canonical_timestamp(value)))
        self._kind_index, self._episodes = kinds, episodes

    def _episode_at(self, event_at: str) -> str | None:
        self._ensure_index()
        assert self._episodes is not None
        for record in self._episodes:
            value = record.get("at")
            if isinstance(value, str) and canonical_timestamp(value) == event_at:
                return str(record["kind"])
        return None

    def _append(self, record: Mapping[str, Any]) -> None:
        self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n"
        fd = os.open(
            self._path,
            os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_CLOEXEC", 0),
            0o600,
        )
        try:
            start = os.fstat(fd).st_size
            if start and os.pread(fd, 1, start - 1) != b"\n":
                raise ValueError("incomplete history record")
            data = line.encode("utf-8")
            try:
                written = os.write(fd, data)
                if written != len(data):
                    raise OSError("incomplete history write")
                os.fsync(fd)
            except OSError:
                self._kind_index = None
                self._episodes = None
                try:
                    os.ftruncate(fd, start)
                    os.fsync(fd)
                except OSError as rollback_error:
                    raise OSError("history append rollback is uncertain") from rollback_error
                raise
        finally:
            os.close(fd)


def summarize_episode(
    records: list[dict[str, Any]],
    *,
    physical_kind: BlackoutKind | str | None = None,
) -> EpisodeHistoryRecord | None:
    """Summarize one closed episode using explicit daemon provenance.

    Raw ``CAL`` is deliberately ignored for classification. Missing or unknown
    provenance cannot establish a blackout or a self-test.
    """
    if physical_kind not in {
        BlackoutKind.BLACKOUT_REAL,
        BlackoutKind.BLACKOUT_TEST,
    }:
        return None
    return _summarize_known_episode(records, physical_kind)


def _summarize_known_episode(
    records: list[dict[str, Any]], physical_kind: BlackoutKind | str | None
) -> EpisodeHistoryRecord | None:
    bounds = _discharge_bounds(records)
    if bounds is None:
        return None
    start_index, end_index = bounds
    discharge = records[start_index : end_index + 1]
    start_at = _parse_timestamp(str(discharge[0].get("at")))
    end_at = _parse_timestamp(str(discharge[-1].get("at")))
    start = canonical_timestamp(str(discharge[0].get("at")))
    duration = max(0, round((end_at - start_at).total_seconds()))
    discharge_percentages = [
        float(row["battery_pct"]) for row in discharge if _finite_number(row.get("battery_pct"))
    ]
    first_active = next(iter(discharge_percentages), None)
    baseline = _last_percentage(records[:start_index])
    if baseline is None and discharge_percentages:
        baseline = first_active
    elif first_active is not None and _proves_one_point_plateau(
        records[:start_index], first_active
    ):
        baseline = first_active + 1.0
    depth = (
        max(0.0, baseline - min(discharge_percentages))
        if baseline is not None and discharge_percentages
        else None
    )
    kind = "self_test" if _is_test_kind(physical_kind) else "blackout"
    summary = EpisodeHistoryRecord(
        kind=kind,
        at=start,
        duration_s=duration,
        depth_pct=depth,
        efc=depth / 100.0 if depth is not None else None,
    )
    metrics = _response_metrics(records, start_index, end_index, start_at)
    if "load_pct" in metrics:
        summary["load_pct"] = metrics["load_pct"]
    if "pre_v" in metrics:
        summary["pre_v"] = metrics["pre_v"]
    if "early_v" in metrics:
        summary["early_v"] = metrics["early_v"]
    if "sag_v" in metrics:
        summary["sag_v"] = metrics["sag_v"]
    if "min_v" in metrics:
        summary["min_v"] = metrics["min_v"]
    if "min_at_s" in metrics:
        summary["min_at_s"] = metrics["min_at_s"]
    return summary


def _response_metrics(
    records: list[dict[str, Any]],
    start_index: int,
    end_index: int,
    start_at: datetime,
) -> ResponseMetrics:
    pre_discharge_voltages = [
        float(row["battery_v"])
        for row in records[:start_index]
        if 0.0
        < (start_at - _parse_timestamp(str(row.get("at")))).total_seconds()
        <= PRE_DISCHARGE_WINDOW_SECONDS
        and _finite_number(row.get("battery_v"))
    ]
    early_rows = [
        row
        for row in records[start_index : end_index + 1]
        if 0.0
        <= (_parse_timestamp(str(row.get("at"))) - start_at).total_seconds()
        <= EARLY_DISCHARGE_RESPONSE_WINDOW_SECONDS
    ]
    early_voltages = [
        float(row["battery_v"]) for row in early_rows if _finite_number(row.get("battery_v"))
    ]
    early_loads = [
        float(row["load_pct"]) for row in early_rows if _finite_number(row.get("load_pct"))
    ]
    discharge = records[start_index:end_index]
    voltage_points = [
        (row, float(row["battery_v"])) for row in discharge if _finite_number(row.get("battery_v"))
    ]
    metrics = ResponseMetrics()
    if early_loads:
        metrics["load_pct"] = round(float(median(early_loads)), 1)
    if pre_discharge_voltages:
        metrics["pre_v"] = round(float(median(pre_discharge_voltages)), 1)
    if early_voltages:
        # The UPS reports voltage in coarse plateaus, and the voltage step does
        # not necessarily coincide with the status transition.
        metrics["early_v"] = round(min(early_voltages), 1)
    if "pre_v" in metrics and "early_v" in metrics:
        metrics["sag_v"] = round(metrics["pre_v"] - metrics["early_v"], 1)
    if voltage_points:
        min_row, min_v = min(voltage_points, key=lambda point: point[1])
        metrics["min_v"] = round(min_v, 1)
        metrics["min_at_s"] = round(
            (_parse_timestamp(str(min_row.get("at"))) - start_at).total_seconds()
        )
    return metrics


def _discharge_bounds(records: list[dict[str, Any]]) -> tuple[int, int] | None:
    start = next((index for index, row in enumerate(records) if _is_on_battery(row)), None)
    if start is None:
        return None
    for index, row in enumerate(records[start + 1 :], start=start + 1):
        if not _is_on_battery(row):
            return start, index
    return start, len(records) - 1


def _last_percentage(records: list[dict[str, Any]]) -> float | None:
    return next(
        (
            float(row["battery_pct"])
            for row in reversed(records)
            if _finite_number(row.get("battery_pct"))
        ),
        None,
    )


def _proves_one_point_plateau(records: list[dict[str, Any]], first_active: float) -> bool:
    """Accept only an exact, contiguous upper-to-lower one-point transition."""
    samples: list[tuple[datetime, float]] = []
    for row in reversed(records):
        if not _is_online(row) or not _finite_number(row.get("battery_pct")):
            break
        at = _parse_timestamp(str(row.get("at")))
        if samples and samples[-1][0] - at != timedelta(seconds=1):
            break
        samples.append((at, float(row["battery_pct"])))
        if len(samples) == 5:
            break
    samples.reverse()
    values = [value for _, value in samples]
    if len(values) < 3:
        return False
    for split in range(2, len(values)):
        upper = values[:split]
        lower = values[split:]
        if (
            all(value == upper[0] for value in upper)
            and all(value == lower[0] for value in lower)
            and lower[0] == first_active
            and upper[0] - lower[0] == 1.0
        ):
            return True
    return False


def _is_on_battery(record: dict[str, Any]) -> bool:
    status = str(record.get("status", "")).split()
    return "OB" in status or "CAL" in status


def _is_online(record: dict[str, Any]) -> bool:
    return "OL" in str(record.get("status", "")).split()


def _is_test_kind(physical_kind: BlackoutKind | str | None) -> bool:
    return physical_kind in {BlackoutKind.BLACKOUT_TEST, BlackoutKind.BLACKOUT_TEST.value}


def _finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _finite_float(value: Any) -> float | None:
    return float(value) if _finite_number(value) else None


def canonical_timestamp(value: str) -> str:
    """Return the canonical UTC event key, with exactly one-second precision."""
    return utc_second(value)


def _ir_update_cutoff(record: Mapping[str, Any]) -> str | None:
    changes = record.get("changes")
    if not isinstance(changes, Mapping) or not changes:
        raise ValueError("model update changes must be a non-empty object")
    if "physics.ir_compensation.k_volts_per_percent" not in changes:
        return None
    evidence_at = record.get("evidence_at")
    if not isinstance(evidence_at, str):
        raise ValueError("IR model update evidence timestamp is missing")
    return canonical_timestamp(evidence_at)


def _parse_timestamp(value: str) -> datetime:
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError("history timestamp must include a timezone")
    return moment.astimezone(timezone.utc)


def _canonical_receipt(receipt: Mapping[str, Any]) -> dict[str, Any]:
    if set(receipt) == {"event_at", "evidence_at", "changes", "reason"}:
        receipt = {
            "kind": "model_update",
            "at": receipt["evidence_at"],
            **receipt,
        }
    required = {"kind", "at", "event_at", "evidence_at", "changes", "reason"}
    if set(receipt) != required or receipt.get("kind") != "model_update":
        raise ValueError("model receipt must contain exactly the model_update fields")
    changes = receipt["changes"]
    if not isinstance(changes, Mapping) or not changes:
        raise ValueError("model receipt changes must be a non-empty object")
    return {
        "kind": "model_update",
        "at": canonical_timestamp(str(receipt["at"])),
        "event_at": canonical_timestamp(str(receipt["event_at"])),
        "evidence_at": canonical_timestamp(str(receipt["evidence_at"])),
        "changes": {str(field): dict(change) for field, change in changes.items()},
        "reason": receipt["reason"],
    }


def _canonical_observation(record: Mapping[str, Any]) -> dict[str, Any]:
    required = {"kind", "event_at", "estimate", "evidence_at", "uncertainty", "reason"}
    if set(record) != required or record.get("kind") != "ir_observation":
        raise ValueError("IR observation has invalid fields")
    estimate = record["estimate"]
    uncertainty = record["uncertainty"]
    if not _finite_number(estimate) or not _finite_number(uncertainty):
        raise ValueError("IR observation values must be finite")
    reason = record["reason"]
    if not isinstance(reason, str) or not reason:
        raise ValueError("IR observation reason must be non-empty text")
    return {
        "kind": "ir_observation",
        "event_at": canonical_timestamp(str(record["event_at"])),
        "estimate": float(estimate),
        "evidence_at": canonical_timestamp(str(record["evidence_at"])),
        "uncertainty": float(uncertainty),
        "reason": reason,
    }
