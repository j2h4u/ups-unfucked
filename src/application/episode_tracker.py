"""Select outage and recharge evidence without performing storage I/O."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum

from src.domain.recharge import recharge_eligible
from src.domain.values import (
    PRE_DISCHARGE_WINDOW_SECONDS,
    BlackoutKind,
    PhysicalObservation,
    confirmed_outage,
)


class EpisodePhase(Enum):
    QUIET = "quiet"
    DISCHARGE = "discharge"
    RECHARGE = "recharge"
    POST_FULL = "post_full"


@dataclass(frozen=True, slots=True)
class EpisodeUpdate:
    """Evidence selected for persistence and any episode closed by this sample."""

    rows: tuple[dict[str, object], ...] = ()
    completed: tuple[dict[str, object], ...] | None = None
    kind: BlackoutKind = BlackoutKind.BLACKOUT_REAL


class EpisodeTracker:
    """Track selected samples independently of the speed of persistent storage."""

    def __init__(self, *, silent_window_sec: float | None = None) -> None:
        self._window = (
            timedelta(seconds=silent_window_sec) if silent_window_sec is not None else None
        )
        self._recent: deque[PhysicalObservation] = deque(maxlen=PRE_DISCHARGE_WINDOW_SECONDS + 1)
        self._silent: list[PhysicalObservation] = []
        self._phase = EpisodePhase.QUIET
        self._active: list[dict[str, object]] = []
        self._kind = BlackoutKind.BLACKOUT_REAL
        self._recharge_start: PhysicalObservation | None = None
        self._post_full_until: datetime | None = None

    @property
    def phase(self) -> EpisodePhase:
        return self._phase

    def observe(
        self, observation: PhysicalObservation, physical_kind: BlackoutKind
    ) -> EpisodeUpdate:
        if physical_kind in {BlackoutKind.BLACKOUT_REAL, BlackoutKind.BLACKOUT_TEST} and _active(
            observation.raw_status
        ):
            return self._observe_active(observation, physical_kind)
        if physical_kind == BlackoutKind.ONLINE:
            return self._observe_online(observation)
        return EpisodeUpdate()

    def _observe_active(
        self, observation: PhysicalObservation, kind: BlackoutKind
    ) -> EpisodeUpdate:
        row = _sample(observation)
        if self.phase is EpisodePhase.DISCHARGE:
            self._active.append(row)
            hard_ob = confirmed_outage(observation.raw_status, observation.input_voltage_v)
            if kind == BlackoutKind.BLACKOUT_REAL and (
                self._kind != BlackoutKind.UNKNOWN or hard_ob
            ):
                self._kind = kind
            return EpisodeUpdate((row,))
        context = {_time(item): item for item in self._recent}
        context.update({_time(item): item for item in self._silent})
        self._active = [_sample(item) for item in sorted(context.values(), key=_time)] + [row]
        rows = tuple(_sample(item) for item in sorted(self._silent, key=_time)) + (row,)
        self._silent.clear()
        self._kind = kind
        self._phase = EpisodePhase.DISCHARGE
        self._post_full_until = None
        return EpisodeUpdate(rows)

    def _observe_online(self, observation: PhysicalObservation) -> EpisodeUpdate:
        if self.phase is EpisodePhase.DISCHARGE:
            row = _sample(observation)
            completed = (*self._active, row)
            self._active = []
            self._post_full_until = _deadline(observation, self._window)
            self._phase = (
                EpisodePhase.RECHARGE
                if _below_full(observation)
                else EpisodePhase.POST_FULL
                if self._post_full_until is not None
                else EpisodePhase.QUIET
            )
            self._remember(observation, pending=False)
            kind, self._kind = self._kind, BlackoutKind.BLACKOUT_REAL
            return EpisodeUpdate((row,), completed, kind)
        if self.phase is EpisodePhase.RECHARGE:
            return self._recharge(observation)
        if self.phase is EpisodePhase.POST_FULL:
            if _below_full(observation):
                self._phase = EpisodePhase.RECHARGE
                self._post_full_until = None
                return self._recharge(observation)
            assert self._post_full_until is not None
            if _time(observation) <= self._post_full_until:
                self._remember(observation, pending=False)
                return EpisodeUpdate((_sample(observation),))
            self._post_full_until = None
            self._phase = EpisodePhase.QUIET
        self._remember(observation, pending=True)
        return EpisodeUpdate()

    def _recharge(self, observation: PhysicalObservation) -> EpisodeUpdate:
        self._remember(observation, pending=False)
        if _below_full(observation):
            self._post_full_until = None
        else:
            self._post_full_until = _deadline(observation, self._window)
            self._phase = (
                EpisodePhase.POST_FULL if self._post_full_until is not None else EpisodePhase.QUIET
            )
        return EpisodeUpdate((_sample(observation),))

    def recharge_start(self) -> PhysicalObservation | None:
        return self._recharge_start

    def recharge_last(self) -> PhysicalObservation | None:
        return self._recent[-1] if self.phase is EpisodePhase.RECHARGE and self._recent else None

    def restore(self, records: Sequence[Mapping[str, object]]) -> None:
        """Restore the durable tail before replaying newer live observations."""
        if not records:
            return
        if _active(records[-1].get("status")):
            start = len(records) - 1
            while start > 0 and _active(records[start - 1].get("status")):
                start -= 1
            context = start
            while (
                context > 0 and start - context < 5 and _online(records[context - 1].get("status"))
            ):
                context -= 1
            self._restore_recent(records[context:start])
            self._active = [dict(row) for row in records[context:]]
            self._kind = (
                BlackoutKind.BLACKOUT_REAL
                if any(
                    confirmed_outage(row.get("status"), row.get("input_v"))
                    for row in records[start:]
                )
                else BlackoutKind.UNKNOWN
            )
            self._phase = EpisodePhase.DISCHARGE
        elif _online(records[-1].get("status")):
            self._restore_online(records)

    def _restore_online(self, records: Sequence[Mapping[str, object]]) -> None:
        self._restore_recent(records)
        last = self._recent[-1] if self._recent else None
        if last is None or not _charging(last.raw_status) or not _below_full(last):
            return
        self._phase = EpisodePhase.RECHARGE
        if not recharge_eligible(last):
            return
        start = len(records) - 1
        while (
            start > 0
            and recharge_eligible(_from_row(records[start - 1]))
            and _parse_time(str(records[start]["at"])) - _parse_time(str(records[start - 1]["at"]))
            == timedelta(seconds=1)
        ):
            start -= 1
        self._recharge_start = _from_row(records[start])

    def _restore_recent(self, records: Sequence[Mapping[str, object]]) -> None:
        for row in records[-(PRE_DISCHARGE_WINDOW_SECONDS + 1) :]:
            if not _online(row.get("status")):
                self._recent.clear()
                continue
            try:
                self._remember(_from_row(row), pending=False)
            except (KeyError, ValueError):
                self._recent.clear()

    def _remember(self, observation: PhysicalObservation, *, pending: bool) -> None:
        if not _online(observation.raw_status):
            self._recent.clear()
            self._silent.clear()
            return
        if self._recent and _time(observation) - _time(self._recent[-1]) != timedelta(seconds=1):
            self._recent.clear()
        self._recent.append(observation)
        if pending and self._window is not None:
            self._silent.append(observation)
            cutoff = _time(observation) - self._window
            self._silent = [item for item in self._silent if _time(item) >= cutoff]


def _sample(observation: PhysicalObservation) -> dict[str, object]:
    return {
        "at": _time(observation).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "battery_v": observation.battery_voltage_v,
        "battery_pct": observation.battery_pct,
        "runtime_s": observation.runtime_s,
        "load_pct": observation.load_percent,
        "input_v": observation.input_voltage_v,
        "output_v": observation.output_v,
        "status": observation.raw_status,
    }


def _from_row(row: Mapping[str, object]) -> PhysicalObservation:
    return PhysicalObservation(
        monotonic_ns=0,
        wall_time_utc=_parse_time(str(row["at"])),
        raw_status=str(row["status"]),
        battery_voltage_v=_number(row.get("battery_v")),
        load_percent=_number(row.get("load_pct")),
        input_voltage_v=_number(row.get("input_v")),
        battery_pct=_number(row.get("battery_pct")),
        runtime_s=_number(row.get("runtime_s")),
        output_v=_number(row.get("output_v")),
    )


def _number(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    return None


def _time(observation: PhysicalObservation) -> datetime:
    at = observation.wall_time_utc
    return (at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)).astimezone(
        timezone.utc
    )


def _parse_time(value: str) -> datetime:
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError("telemetry timestamp must include a timezone")
    return moment.astimezone(timezone.utc)


def _active(status: object) -> bool:
    return bool({"OB", "CAL"} & set(str(status).split()))


def _online(status: object) -> bool:
    return "OL" in str(status).split() and not _active(status)


def _charging(status: object) -> bool:
    return _online(status) and "CHRG" in str(status).split()


def _below_full(observation: PhysicalObservation) -> bool:
    return observation.battery_pct is not None and observation.battery_pct < 100.0


def _deadline(observation: PhysicalObservation, window: timedelta | None) -> datetime | None:
    if observation.battery_pct != 100.0 or window is None:
        return None
    return _time(observation) + window
