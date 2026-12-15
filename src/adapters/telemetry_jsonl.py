"""Direct, best-effort writer for the eight-field telemetry stream."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from src.adapters.battery_history import (
    BatteryHistory,
    canonical_timestamp,
)
from src.adapters.jsonl_errors import EventCorruptionError, UncertainTelemetryAppend
from src.adapters.minimal_event_file import (
    MinimalEvent,
    TelemetrySample,
    append_many,
    recover_tail,
)
from src.adapters.minimal_event_file import read as _read
from src.adapters.telemetry_evidence import evidence_row
from src.application.episode_tracker import EpisodeUpdate
from src.application.errors import UncertainAppendError
from src.domain.values import (
    PRE_DISCHARGE_WINDOW_SECONDS,
    BlackoutKind,
    confirmed_outage,
    status_flags,
)

logger = logging.getLogger(__name__)


def _file_identity(path: Path) -> tuple[int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


class TelemetryJsonlWriter:
    """Persist selected telemetry and reconcile completed durable episodes."""

    def __init__(self, model_data_dir: str | Path) -> None:
        self._path = Path(model_data_dir) / "telemetry.jsonl"
        self._history = BatteryHistory(self._path.with_name("history.jsonl"))
        self._reconcile_records: tuple[TelemetrySample, ...] | None = None
        self._startup_records: tuple[TelemetrySample, ...] | None = None
        self._startup_stat: tuple[int, int, int] | None = None
        self._restore_pending = True
        try:
            recover_tail(self._path)
            before = _file_identity(self._path)
            records = _read(self._path).records if self._path.exists() else ()
            self._startup_stat = _file_identity(self._path)
            self._startup_records = records if before == self._startup_stat else None
            self._restore_pending = False
            self._reconcile_records = records
            self.retry_reconciliation()
        except (EventCorruptionError, OSError, ValueError):
            logger.exception("Cannot restore telemetry history")

    def read_feedback_records(self) -> tuple[TelemetrySample, ...]:
        """Reuse the startup snapshot only while the file is unchanged."""
        records = self._startup_records
        self._startup_records = None
        if records is not None and self._startup_stat == _file_identity(self._path):
            return records
        return _read(self._path).records if self._path.exists() else ()

    def restore_records(self) -> tuple[TelemetrySample, ...]:
        """Return the restored snapshot, or surface an incomplete restore."""
        if self._restore_pending:
            raise OSError("telemetry restore failed")
        return self.read_feedback_records()

    def retry_reconciliation(self) -> None:
        """Retry history repair independently of raw telemetry restoration."""
        if self._reconcile_records is not None:
            self._reconcile_closed_episodes(self._reconcile_records)
            self._reconcile_records = None

    def persist_rows(self, update: EpisodeUpdate) -> None:
        if update.rows:
            try:
                append_many(self._path, tuple(evidence_row(row) for row in update.rows))
            except UncertainTelemetryAppend as error:
                raise UncertainAppendError(str(error)) from error

    def persist_summary(self, update: EpisodeUpdate) -> None:
        if update.completed is not None:
            self._history.episode(
                [evidence_row(row) for row in update.completed], physical_kind=update.kind
            )

    def _reconcile_closed_episodes(self, records: tuple[TelemetrySample, ...]) -> None:
        """Recover summaries whose raw terminal OL was durable before a restart."""
        candidates = _closed_episodes(records)
        if not candidates:
            return
        episode_starts = {
            at
            for at, kind in self._history.event_kinds().items()
            if kind in {"blackout", "self_test"}
        }
        for start, end in candidates:
            start_at = _canonical_sample_time(records[start])
            if any(at >= start_at for at in episode_starts):
                continue
            if not any(
                confirmed_outage(row["status"], row["input_v"]) for row in records[start:end]
            ):
                logger.warning("Cannot recover episode %s: origin is unknown", start_at)
                continue
            context_start = max(0, start - PRE_DISCHARGE_WINDOW_SECONDS - 1)
            while context_start < start and any(
                _active_status(row.get("status")) for row in records[context_start:start]
            ):
                context_start += 1
            recovered = [dict(row) for row in records[context_start : end + 1]]
            self._history.episode(recovered, physical_kind=BlackoutKind.BLACKOUT_REAL)

    def event_kinds(self) -> dict[str, str]:
        """Expose the small history index needed to avoid repeat feedback."""
        return self._history.event_kinds()

    def self_test_attempts(self) -> tuple[str, ...]:
        return self._history.self_test_attempts()

    def recent_self_test_attempt(self, cutoff: datetime) -> bool:
        return self._history.recent_self_test_attempt(cutoff)

    def record_self_test_attempt(self, at: datetime) -> None:
        self._history.self_test_attempt(at)

    def record_ir_observation(self, observation: Mapping[str, Any] | object) -> bool:
        """Persist an extracted IR observation in the existing history file."""
        values = _observation_values(observation)
        return self._history.ir_observation(**values)

    def ir_observations(self) -> list[dict[str, Any]]:
        """Expose persisted, not-yet-consumed IR observations."""
        return self._history.ir_observations()

    def upsert_model_update(self, receipt: Mapping[str, Any]) -> bool:
        """Recover a model receipt into history idempotently."""
        return self._history.upsert_model_update(receipt)


def _observation_values(observation: Mapping[str, Any] | object) -> dict[str, Any]:
    if isinstance(observation, Mapping):

        def get(key: str) -> Any:
            return observation[key]
    else:

        def get(key: str) -> Any:
            return getattr(observation, key)

    return {
        "event_at": str(get("event_at")),
        "estimate": float(get("estimate")),
        "evidence_at": str(get("evidence_at")),
        "uncertainty": float(get("uncertainty")),
        "reason": str(get("reason")),
    }


def _canonical_sample_time(record: TelemetrySample) -> str:
    return canonical_timestamp(record["at"])


def _closed_episodes(
    records: tuple[TelemetrySample, ...],
) -> list[tuple[int, int]]:
    episodes = []
    start = None
    for index, record in enumerate(records):
        if _active_status(record.get("status")):
            if start is None:
                start = index
        elif start is not None:
            if _online_status(record.get("status")):
                episodes.append((start, index))
            start = None
    return episodes


def _active_status(status: object) -> bool:
    flags = status_flags(status)
    return "OB" in flags or "CAL" in flags


def _online_status(status: object) -> bool:
    return "OL" in status_flags(status)


def read(path: Path) -> MinimalEvent:
    """Read the canonical strict telemetry stream for composition callers."""
    return _read(path)
