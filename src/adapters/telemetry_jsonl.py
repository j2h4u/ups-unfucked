"""Direct, best-effort writer for the eight-field telemetry stream."""

from __future__ import annotations

import logging
import math
import time
from collections import deque
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from src.adapters.battery_history import (
    PRE_DISCHARGE_VOLTAGE_SLIDING_WINDOW_SECONDS,
    BatteryHistory,
    canonical_timestamp,
)
from src.adapters.jsonl_errors import EventCorruptionError
from src.adapters.minimal_event_file import (
    MinimalEvent,
    TelemetrySample,
    append,
    append_many,
    recover_tail,
    sample,
)
from src.adapters.minimal_event_file import read as _read
from src.domain.values import BlackoutKind, PhysicalObservation

logger = logging.getLogger(__name__)
_RETRY_SECONDS = 30.0


def _file_identity(path: Path) -> tuple[int, int, int] | None:
    try:
        stat = path.stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_size, stat.st_mtime_ns


class TelemetryJsonlWriter:
    """Append only samples that carry physical outage/recharge evidence.

    An unfinished OB/CAL tail is recovered from the append-only stream so a
    daemon restart can close it on the first OL observation.  Ordinary OL
    tails remain silent until a new episode starts.
    """

    def __init__(
        self, model_data_dir: str | Path, *, silent_window_sec: float | None = None
    ) -> None:
        self._path = Path(model_data_dir) / "telemetry.jsonl"
        self._history = BatteryHistory(self._path.with_name("history.jsonl"))
        self._episode_active = False
        self._episode_records: list[dict[str, object]] = []
        self._episode_kind: BlackoutKind = BlackoutKind.BLACKOUT_REAL
        self._completed_episodes: deque[tuple[dict[str, object], ...]] = deque()
        self._pending_summaries: deque[tuple[list[dict[str, object]], BlackoutKind]] = deque()
        self._summary_replay_needed = False
        self._recharging = False
        self._silent_window = (
            timedelta(seconds=silent_window_sec) if silent_window_sec is not None else None
        )
        self._recent_online: deque[PhysicalObservation] = deque(
            maxlen=PRE_DISCHARGE_VOLTAGE_SLIDING_WINDOW_SECONDS + 1
        )
        self._silent_observations: list[PhysicalObservation] = []
        self._post_full_until: datetime | None = None
        self._recharge_start: PhysicalObservation | None = None
        self._reconcile_records: tuple[TelemetrySample, ...] | None = None
        self._startup_records: tuple[TelemetrySample, ...] | None = None
        self._startup_stat: tuple[int, int, int] | None = None
        self._retry_after = 0.0
        self._restore_pending = True
        try:
            recover_tail(self._path)
            before = _file_identity(self._path)
            records = _read(self._path).records if self._path.exists() else ()
            self._startup_stat = _file_identity(self._path)
            self._startup_records = records if before == self._startup_stat else None
            self._restore_active_episode(records)
            self._restore_pending = False
            self._reconcile_records = records
            self._reconcile_closed_episodes(records)
            self._reconcile_records = None
        except (EventCorruptionError, OSError, ValueError):
            self._retry_after = time.monotonic() + _RETRY_SECONDS
            logger.exception("Cannot restore telemetry history")

    def read_feedback_records(self) -> tuple[TelemetrySample, ...]:
        """Reuse the startup snapshot only while the file is unchanged."""
        records = self._startup_records
        self._startup_records = None
        if records is not None and self._startup_stat == _file_identity(self._path):
            return records
        return _read(self._path).records if self._path.exists() else ()

    def _restore_active_episode(self, records: tuple[TelemetrySample, ...]) -> None:
        if not records:
            return
        if _active_status(records[-1].get("status")):
            active_start = len(records) - 1
            while active_start > 0 and _active_status(records[active_start - 1].get("status")):
                active_start -= 1
            context_start = active_start
            while (
                context_start > 0
                and active_start - context_start < 5
                and _online_status(records[context_start - 1].get("status"))
            ):
                context_start -= 1
            context = records[context_start:active_start]
            self._restore_recent_online(context)
            self._episode_records = [dict(record) for record in records[context_start:]]
            self._episode_active = True
        elif _online_status(records[-1].get("status")):
            self._restore_online_tail(records)
        # Provenance is process-local; an active tail from a prior daemon is
        # never allowed to become a self-test after restart.
        self._episode_kind = BlackoutKind.BLACKOUT_REAL

    def _restore_online_tail(self, records: tuple[TelemetrySample, ...]) -> None:
        self._restore_recent_online(records)
        # Resume only an explicit charger state. A plain below-full OL can be
        # a stale firmware percentage and must not create endless data.
        last = self._recent_online[-1] if self._recent_online else None
        self._recharging = (
            last is not None and _charging_status(last.raw_status) and _below_full(last)
        )
        if not self._recharging:
            return
        start = len(records) - 1
        while (
            start > 0
            and _charging_status(records[start - 1].get("status"))
            and _parse_observation_time(records[start]["at"])
            - _parse_observation_time(records[start - 1]["at"])
            == timedelta(seconds=1)
        ):
            start -= 1
        # Preserve the first durable charging point so a daemon restart does
        # not throw away an already useful charge slope.
        self._recharge_start = _observation_from_row(records[start])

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
        if not episode_starts:
            candidates = candidates[-1:]
        for start, end in candidates:
            start_at = _canonical_sample_time(records[start])
            if any(at >= start_at for at in episode_starts):
                continue
            if not any(
                "OB" in row["status"].split() and row["input_v"] == 0 for row in records[start:end]
            ):
                logger.warning("Cannot recover episode %s: origin is unknown", start_at)
                continue
            context_start = max(0, start - PRE_DISCHARGE_VOLTAGE_SLIDING_WINDOW_SECONDS - 1)
            while context_start < start and any(
                _active_status(row.get("status")) for row in records[context_start:start]
            ):
                context_start += 1
            recovered = [dict(row) for row in records[context_start : end + 1]]
            self._history.episode(recovered, physical_kind=BlackoutKind.BLACKOUT_REAL)
            self._completed_episodes.append(tuple(recovered))

    def write(self, observation: PhysicalObservation, physical_kind: BlackoutKind) -> bool:
        """Append one eligible sample; return whether a line was written."""
        self._retry_restore()
        if self._reconcile_records is not None and time.monotonic() >= self._retry_after:
            try:
                self._reconcile_closed_episodes(self._reconcile_records)
            except (OSError, ValueError):
                self._retry_after = time.monotonic() + _RETRY_SECONDS
                logger.exception("Cannot recover episode summaries; will retry")
            else:
                self._reconcile_records = None
        self._retry_summary()
        if physical_kind in {
            BlackoutKind.BLACKOUT_REAL,
            BlackoutKind.BLACKOUT_TEST,
        } and _active_status(observation.raw_status):
            if self._episode_active:
                row = _sample(observation)
                append(self._path, row)
                self._episode_records.append(row)
                if physical_kind == BlackoutKind.BLACKOUT_REAL:
                    self._episode_kind = physical_kind
                return True
            context = self._event_context_rows()
            row = _sample(observation)
            pending = sorted(self._silent_observations, key=_observation_time)
            append_many(self._path, [*(_sample(item) for item in pending), row])
            self._silent_observations.clear()
            if not self._episode_active:
                self._episode_kind = (
                    physical_kind
                    if physical_kind == BlackoutKind.BLACKOUT_TEST
                    else BlackoutKind.BLACKOUT_REAL
                )
            self._episode_active = True
            self._recharging = False
            self._episode_records = [*context, row]
            self._post_full_until = None
            return True
        if physical_kind == BlackoutKind.ONLINE:
            return self._write_online(observation)
        return False

    def _retry_restore(self) -> None:
        if not self._restore_pending or time.monotonic() < self._retry_after:
            return
        try:
            recover_tail(self._path)
            records = _read(self._path).records if self._path.exists() else ()
            if not self._episode_active:
                self._restore_active_episode(records)
            self._reconcile_records = records
            self._restore_pending = False
        except (EventCorruptionError, OSError, ValueError):
            self._retry_after = time.monotonic() + _RETRY_SECONDS
            logger.exception("Cannot restore telemetry history; will retry")

    def _write_online(self, observation: PhysicalObservation) -> bool:
        if self._episode_active:
            row = _sample(observation)
            append(self._path, row)
            self._episode_records.append(row)
            self._episode_active = False
            self._recharging = _below_full(observation)
            self._post_full_until = _post_full_deadline(observation, self._silent_window)
            self._remember_recent_observation(observation, pending=False)
            records = self._episode_records
            self._episode_records = []
            if self._pending_summaries:
                self._summary_replay_needed = True
                logger.error("Summary backlog: later episodes will be recovered from telemetry")
            else:
                self._pending_summaries.append((records, self._episode_kind))
            self._episode_kind = BlackoutKind.BLACKOUT_REAL
            self._retry_summary()
            return True
        if self._recharging:
            return self._write_recharge(observation)
        if self._post_full_until is not None:
            if _below_full(observation):
                self._recharging = True
                self._post_full_until = None
                return self._write_recharge(observation)
            if _observation_time(observation) <= self._post_full_until:
                append(self._path, _sample(observation))
                self._remember_recent_observation(observation, pending=False)
                return True
            self._post_full_until = None
        self._remember_silent_observation(observation)
        return False

    def _write_recharge(self, observation: PhysicalObservation) -> bool:
        row = _sample(observation)
        append(self._path, row)
        self._remember_recent_observation(observation, pending=False)
        if _below_full(observation):
            self._post_full_until = None
        else:
            self._recharging = False
            self._post_full_until = _post_full_deadline(observation, self._silent_window)
        return True

    def take_completed_episode(self) -> tuple[dict[str, object], ...] | None:
        """Return a newly closed episode once, after its telemetry is durable."""
        return self._completed_episodes.popleft() if self._completed_episodes else None

    def event_kinds(self) -> dict[str, str]:
        """Expose the small history index needed to avoid repeat feedback."""
        return self._history.event_kinds()

    def self_test_attempts(self) -> tuple[str, ...]:
        return self._history.self_test_attempts()

    def recent_self_test_attempt(self, cutoff: datetime) -> bool:
        return self._history.recent_self_test_attempt(cutoff)

    def record_self_test_attempt(self, at: datetime) -> None:
        self._history.self_test_attempt(at)

    def recharge_start(self) -> PhysicalObservation | None:
        """Return the durable start of an unfinished explicit recharge."""
        return self._recharge_start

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

    def _remember_silent_observation(self, observation: PhysicalObservation) -> None:
        self._remember_recent_observation(observation, pending=True)

    def _retry_summary(self) -> None:
        if time.monotonic() < self._retry_after:
            return
        if not self._pending_summaries:
            self._replay_delayed_summaries()
            return
        records, kind = self._pending_summaries[0]
        try:
            self._history.episode(records, physical_kind=kind)
        except (OSError, ValueError):
            self._retry_after = time.monotonic() + _RETRY_SECONDS
            logger.exception("Cannot persist episode summary; will retry")
            return
        self._completed_episodes.append(tuple(records))
        self._pending_summaries.popleft()
        self._replay_delayed_summaries()

    def _replay_delayed_summaries(self) -> None:
        if self._summary_replay_needed:
            try:
                self._reconcile_closed_episodes(_read(self._path).records)
            except (EventCorruptionError, OSError, ValueError):
                self._retry_after = time.monotonic() + _RETRY_SECONDS
                logger.exception("Cannot replay delayed summaries")
            else:
                self._summary_replay_needed = False

    def _remember_recent_observation(
        self, observation: PhysicalObservation, *, pending: bool
    ) -> None:
        if not _online_status(observation.raw_status):
            self._recent_online.clear()
            self._silent_observations.clear()
            return
        if self._recent_online:
            previous = _observation_time(self._recent_online[-1])
            if _observation_time(observation) - previous != timedelta(seconds=1):
                self._recent_online.clear()
        self._recent_online.append(observation)
        if pending and self._silent_window is not None:
            self._silent_observations.append(observation)
            cutoff = _observation_time(observation) - self._silent_window
            self._silent_observations = [
                item for item in self._silent_observations if _observation_time(item) >= cutoff
            ]

    def _event_context_rows(self) -> list[dict[str, object]]:
        observations = {_observation_time(item): item for item in self._recent_online}
        observations.update({_observation_time(item): item for item in self._silent_observations})
        return [_sample(item) for item in sorted(observations.values(), key=_observation_time)]

    def _restore_recent_online(self, records: tuple[TelemetrySample, ...]) -> None:
        for row in records[-(PRE_DISCHARGE_VOLTAGE_SLIDING_WINDOW_SECONDS + 1) :]:
            if not _online_status(row.get("status")):
                self._recent_online.clear()
                continue
            try:
                observation = _observation_from_row(row)
            except (KeyError, ValueError):
                self._recent_online.clear()
                continue
            self._remember_recent_observation(observation, pending=False)


def _sample(observation: PhysicalObservation) -> dict[str, object]:
    at_text = _observation_time(observation).isoformat(timespec="seconds").replace("+00:00", "Z")
    return dict(
        sample(
            at_text,
            observation.battery_voltage_v,
            observation.battery_pct,
            observation.runtime_s,
            observation.load_percent,
            observation.input_voltage_v,
            observation.output_v,
            observation.raw_status,
        )
    )


def _observation_from_row(row: Mapping[str, object]) -> PhysicalObservation:
    return PhysicalObservation(
        monotonic_ns=0,
        wall_time_utc=_parse_observation_time(str(row["at"])),
        raw_status=str(row["status"]),
        battery_voltage_v=_optional_float(row.get("battery_v")),
        load_percent=_optional_float(row.get("load_pct")),
        input_voltage_v=_optional_float(row.get("input_v")),
        battery_pct=_optional_float(row.get("battery_pct")),
        runtime_s=_optional_float(row.get("runtime_s")),
        output_v=_optional_float(row.get("output_v")),
    )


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


def _observation_time(observation: PhysicalObservation) -> datetime:
    at = observation.wall_time_utc
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return at.astimezone(timezone.utc)


def _parse_observation_time(value: str) -> datetime:
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError("telemetry timestamp must include a timezone")
    return moment.astimezone(timezone.utc)


def _optional_float(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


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


def _below_full(observation: PhysicalObservation) -> bool:
    return observation.battery_pct is not None and observation.battery_pct < 100.0


def _post_full_deadline(
    observation: PhysicalObservation, window: timedelta | None
) -> datetime | None:
    if observation.battery_pct != 100.0 or window is None:
        return None
    return _observation_time(observation) + window


def _active_status(status: object) -> bool:
    flags = str(status).split()
    return "OB" in flags or "CAL" in flags


def _online_status(status: object) -> bool:
    return "OL" in str(status).split()


def _charging_status(status: object) -> bool:
    flags = str(status).split()
    return "OL" in flags and "CHRG" in flags


def read(path: Path) -> MinimalEvent:
    """Read the canonical strict telemetry stream for composition callers."""
    return _read(path)
