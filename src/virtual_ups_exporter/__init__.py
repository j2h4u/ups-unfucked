"""Atomic virtual-UPS safety publication."""

from __future__ import annotations

import logging
import math
import os
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Callable

from src.adapters.atomic_file import atomic_write_text as _atomic_write_text
from src.adapters.deadline import SafetyPublicationError
from src.adapters.deadline import run_with_deadline as _run_with_deadline
from src.application.publication_freshness import (
    MIN_TELEMETRY_LOSS_GRACE_S,
    PollPublicationContext,
    PublicationFreshness,
    PublicationFreshnessState,
    PublicationFreshnessTracker,
    publication_grace_s,
)
from src.application.safety import SafetyCalculation as SafetyCalculation
from src.application.safety import SafetyPublication, make_safety_publication
from src.domain.recharge import recharge_eligible
from src.domain.safety_policy import NUT_STATUS_LOW_BATTERY, validate_shutdown_threshold_minutes
from src.domain.values import BlackoutKind as BlackoutKind
from src.domain.values import FrozenModelSnapshot as FrozenModelSnapshot
from src.domain.values import PhysicalObservation, TrackingEvidence

MAX_VIRTUAL_UPS_BYTES = 16 * 1024
MAX_NUT_VALUE_TEXT = 512
# Standalone exporter default; the composition root derives the production
# value from shutdown policy and NUT transport timing.
MAX_PUBLICATION_AGE_SEC = MIN_TELEMETRY_LOSS_GRACE_S
# A sub-second alarm produced false failures when the host was briefly under
# memory or scheduler pressure.  The systemd watchdog remains the outer safety
# boundary; this only prevents a genuinely stuck filesystem call from hanging
# until then.
PUBLICATION_DEADLINE_SEC = 60.0
INVALIDATION_DEADLINE_SEC = 10.0
# The UPS reports charge in whole percentage points. Waiting for two steps
# halves the quantization error before presenting a necessarily approximate ETA.
RECHARGE_ETA_MIN_GAIN_PERCENT = 2.0
logger = logging.getLogger(__name__)


@dataclass(slots=True)
class RechargeEtaEstimator:
    """Estimate time to full from the observed slope of this recharge."""

    _started_at: datetime | None = None
    _started_percent: float | None = None

    def estimate_seconds(self, observation: PhysicalObservation) -> int | None:
        percent = observation.battery_pct
        if not recharge_eligible(observation):
            self.reset()
            return None
        assert percent is not None
        if self._started_at is None or self._started_percent is None:
            self._start(observation.wall_time_utc, percent)
            return None
        if percent < self._started_percent:
            # A lower reading is a better baseline after charger/firmware
            # settling; keeping the old high point would invent a slower ETA.
            self._start(observation.wall_time_utc, percent)
            return None
        gain_percent = percent - self._started_percent
        elapsed_seconds = (observation.wall_time_utc - self._started_at).total_seconds()
        if gain_percent < RECHARGE_ETA_MIN_GAIN_PERCENT or elapsed_seconds <= 0.0:
            return None
        remaining_percent = max(0.0, 100.0 - percent)
        return round(remaining_percent * elapsed_seconds / gain_percent)

    def _start(self, at: datetime, percent: float) -> None:
        self._started_at = at
        self._started_percent = percent

    def reset(self) -> None:
        self._started_at = None
        self._started_percent = None


@dataclass(frozen=True, slots=True)
class _WaitingForLive:
    archive: tuple[TrackingEvidence, TrackingEvidence] | None = None


@dataclass(frozen=True, slots=True)
class _WaitingForArchive:
    first: PhysicalObservation
    last: PhysicalObservation


@dataclass(frozen=True, slots=True)
class _Settled:
    pass


class VirtualUpsExporter:
    """Publish one complete safety result without consulting mutable model state."""

    def __init__(
        self,
        *,
        virtual_ups_path: Path,
        max_publication_age_s: float = MAX_PUBLICATION_AGE_SEC,
        publication_deadline_s: float = PUBLICATION_DEADLINE_SEC,
        monotonic_clock: Callable[[], float] = time.monotonic,
        recharge_start: PhysicalObservation | None = None,
    ) -> None:
        if not math.isfinite(max_publication_age_s) or max_publication_age_s <= 0.0:
            raise ValueError("max_publication_age_s must be positive and finite")
        if not math.isfinite(publication_deadline_s) or publication_deadline_s <= 0.0:
            raise ValueError("publication_deadline_s must be positive and finite")
        self.virtual_ups_path = Path(virtual_ups_path)
        self._max_publication_age_s = max(MIN_TELEMETRY_LOSS_GRACE_S, max_publication_age_s)
        self._publication_deadline_s = publication_deadline_s
        self._monotonic_clock = monotonic_clock
        self._lock = Lock()
        self._diagnostics_lock = Lock()
        self._recharge_lock = Lock()
        self._on_fatal: Callable[[], None] | None = None
        self._last_publication: SafetyPublication | None = None
        self._last_error: str | None = None
        self._poll_error: str | None = None
        self._storage_error: str | None = None
        self._freshness_tracker = PublicationFreshnessTracker(
            initial_monotonic=self._monotonic_clock(),
            initial_file_age_s=_existing_file_age_s(self.virtual_ups_path),
            max_age_s=self._max_publication_age_s,
        )
        if recharge_start is not None and not recharge_eligible(recharge_start):
            recharge_start = None
        self._recharge_eta = RechargeEtaEstimator(
            recharge_start.wall_time_utc if recharge_start is not None else None,
            recharge_start.battery_pct if recharge_start is not None else None,
        )
        self._recharge_join: _WaitingForLive | _WaitingForArchive | _Settled = _WaitingForLive()

    def set_fatal_callback(self, callback: Callable[[], None]) -> None:
        """Wire the sampler stop before starting the runtime."""
        self._on_fatal = callback

    def restore_recharge_start(self, start: TrackingEvidence, last: TrackingEvidence) -> None:
        """Restore an archived charge only if it joins the current charge."""
        with self._recharge_lock:
            state = self._recharge_join
            if isinstance(state, _WaitingForLive):
                self._recharge_join = _WaitingForLive((start, last))
            elif isinstance(state, _WaitingForArchive):
                self._restore_recharge_if_contiguous(state.first, start, last)

    def _restore_recharge_if_contiguous(
        self, first: PhysicalObservation, start: TrackingEvidence, last: TrackingEvidence
    ) -> None:
        self._recharge_join = _Settled()
        if not all(recharge_eligible(item) for item in (first, start, last)):
            return
        assert first.battery_pct is not None
        assert last.battery_pct is not None
        assert start.battery_pct is not None
        if (
            (first.wall_time_utc.replace(microsecond=0) - last.wall_time_utc).total_seconds() == 1
            and first.battery_pct >= last.battery_pct
            and first.battery_pct >= start.battery_pct
        ):
            self._recharge_eta = RechargeEtaEstimator(start.wall_time_utc, start.battery_pct)

    def _observe_recharge_for_restore(self, observation: PhysicalObservation) -> None:
        state = self._recharge_join
        if isinstance(state, _Settled):
            return
        pct = observation.battery_pct
        if not recharge_eligible(observation):
            self._recharge_join = _Settled()
        elif isinstance(state, _WaitingForArchive):
            assert pct is not None and state.first.battery_pct is not None
            elapsed = (
                observation.wall_time_utc.replace(microsecond=0)
                - state.last.wall_time_utc.replace(microsecond=0)
            ).total_seconds()
            if elapsed != 1 or pct < state.first.battery_pct:
                self._recharge_join = _Settled()
            else:
                self._recharge_join = _WaitingForArchive(state.first, observation)
        elif state.archive is None:
            self._recharge_join = _WaitingForArchive(observation, observation)
        else:
            self._restore_recharge_if_contiguous(observation, *state.archive)

    def publish(self, context: PollPublicationContext) -> SafetyPublication:
        """Atomically publish and return the result derived from one poll."""
        if not math.isfinite(context.poll_latency_ms) or context.poll_latency_ms < 0.0:
            raise ValueError("poll_latency_ms must be finite and non-negative")
        validate_shutdown_threshold_minutes(context.shutdown_threshold_minutes)
        publication = make_safety_publication(context.observation, context.calculation)
        grace = max(
            MIN_TELEMETRY_LOSS_GRACE_S,
            publication_grace_s(context, self._max_publication_age_s),
        )
        with self._lock:
            try:

                def check_age() -> None:
                    observed = context.observed_at_monotonic
                    now = self._monotonic_clock()
                    if observed is not None and (
                        not math.isfinite(observed)
                        or not math.isfinite(now)
                        or now < observed
                        or now - observed >= grace
                    ):
                        raise SafetyPublicationError(
                            "physical observation expired before publication"
                        )

                if context.observed_at_monotonic is not None:
                    check_age()
                metrics = self._virtual_metrics(context, publication)
                payload = "".join(
                    f"{key}: {_nut_value(value) if value is not None else ''}\n"
                    for key, value in metrics.items()
                )
                _write_with_deadline(
                    self.virtual_ups_path,
                    payload,
                    deadline_s=self._publication_deadline_s,
                    before_replace=check_age if context.observed_at_monotonic is not None else None,
                )
                if context.observed_at_monotonic is not None:
                    check_age()
            except (OSError, ValueError, SafetyPublicationError) as exc:
                self._mark_publication_failed(exc)
                if isinstance(exc, SafetyPublicationError):
                    raise
                raise SafetyPublicationError(
                    f"virtual UPS publication failed: {self._last_error}"
                ) from exc
            self._last_publication = publication
            self.clear_channel_error("poll")
            self._freshness_tracker.record_success(
                self._monotonic_clock()
                if context.observed_at_monotonic is None
                else context.observed_at_monotonic,
                max_age_s=grace,
            )
            return publication

    def handle_poll_failure(
        self,
        error: BaseException,
        *,
        now: float | None = None,
        invalidate_reserve: bool = False,
        observation: PhysicalObservation | None = None,
    ) -> PublicationFreshness:
        """Apply grace then publish explicit low-battery fail-safe output."""
        with self._lock:
            self.note_poll_interruption(observation)
            self.record_channel_error("poll", error)
            if invalidate_reserve:
                self._freshness_tracker.limit_to_baseline()
            freshness = self._freshness_locked(self._monotonic_clock() if now is None else now)
            if freshness.state == PublicationFreshnessState.FRESH:
                self._freshness_tracker.mark_temporarily_unavailable()
                freshness = PublicationFreshness(
                    PublicationFreshnessState.TEMPORARILY_UNAVAILABLE,
                    freshness.age_s,
                    freshness.reason,
                    freshness.fail_safe_active,
                )
            publication = self._last_publication
            if publication is not None and publication.virtual_lb_source is not None:
                if freshness.state == PublicationFreshnessState.STALE_FAILED:
                    self._reset_recharge()
                return freshness
            if self._freshness_tracker.fail_safe_active:
                return freshness
            if freshness.state == PublicationFreshnessState.TEMPORARILY_UNAVAILABLE:
                return freshness
            self._reset_recharge()
            if not self._freshness_tracker.has_prior_publication and self._last_publication is None:
                # An unavailable NUT endpoint cannot distinguish an upsd
                # restart from a simultaneous blackout. Without one current
                # physical observation, keep the output absent and retry in
                # this process; synthetic LB would create a false shutdown.
                self._freshness_tracker.mark_stale(fail_safe_active=False)
                return self._freshness_locked(self._monotonic_clock() if now is None else now)
            reason = freshness.reason or "poll unavailable"
            payload = _fail_safe_payload(reason)
            try:
                _write_with_deadline(
                    self.virtual_ups_path,
                    payload,
                    deadline_s=self._publication_deadline_s,
                )
            except (OSError, ValueError, SafetyPublicationError) as exc:
                self._mark_publication_failed(exc)
                raise SafetyPublicationError(
                    f"fail-safe UPS publication failed: {self._last_error}"
                ) from exc
            self._freshness_tracker.mark_stale(fail_safe_active=True)
            logger.warning(
                "Safety low battery published due to lost telemetry: %s",
                reason,
                extra={"event_type": "safety_telemetry_loss_lb"},
            )
            return self._freshness_locked(self._monotonic_clock() if now is None else now)

    def note_poll_interruption(self, observation: PhysicalObservation | None = None) -> None:
        """Break recharge continuity without publishing a superseded poll failure."""
        with self._recharge_lock:
            self._recharge_join = _Settled()
            if observation is not None and {"OB", "CAL"}.intersection(
                observation.raw_status.split()
            ):
                self._recharge_eta.reset()

    def note_recharge_boundary(self) -> None:
        """Discard a charge cycle interrupted by a coalesced physical observation."""
        with self._recharge_lock:
            self._recharge_join = _Settled()
            self._recharge_eta.reset()

    def _reset_recharge(self) -> None:
        with self._recharge_lock:
            self._recharge_eta.reset()

    def freshness(self, *, now: float | None = None) -> PublicationFreshness:
        """Return the typed freshness state without performing I/O."""
        with self._lock:
            return self._freshness_locked(self._monotonic_clock() if now is None else now)

    @property
    def watchdog_healthy(self) -> bool:
        """Allow a responsive monitor to survive the current publication's grace."""
        with self._lock:
            return (
                self._last_publication is not None
                and self._freshness_locked(self._monotonic_clock()).state
                != PublicationFreshnessState.STALE_FAILED
            )

    def record_channel_error(self, channel: str, error: BaseException | str) -> None:
        """Latch one bounded error channel without touching unrelated channels."""
        bounded_error = _bounded_error(error)
        with self._diagnostics_lock:
            self._set_channel_error_locked(channel, bounded_error)
            self._refresh_error_locked()

    def clear_channel_error(self, channel: str) -> None:
        """Clear only the named channel after its explicit recovery condition."""
        with self._diagnostics_lock:
            self._set_channel_error_locked(channel, None)
            self._refresh_error_locked()

    def _set_channel_error_locked(self, channel: str, value: str | None) -> None:
        match channel:
            case "poll":
                self._poll_error = value
            case "storage":
                self._storage_error = value
            case _:
                raise ValueError(f"unknown error channel: {channel}")

    def invalidate_output(self) -> None:
        """Remove an untrusted old output after a publication path failure."""
        with self._lock:
            _run_with_deadline(
                self._invalidate_output_locked,
                deadline_s=min(self._publication_deadline_s, INVALIDATION_DEADLINE_SEC),
                operation_name="publication invalidation",
            )

    def _virtual_metrics(
        self,
        context: PollPublicationContext,
        publication: SafetyPublication,
    ) -> dict[str, object]:
        observation = context.observation
        calculation = context.calculation
        snapshot = context.snapshot
        raw_status = set(observation.raw_status.split())
        charge_percent: float | int | None = calculation.charge_percent
        runtime_seconds: int | None = max(0, round(calculation.runtime_minutes * 60.0))
        with self._recharge_lock:
            self._observe_recharge_for_restore(observation)
            recharge_eta_seconds = self._recharge_eta.estimate_seconds(observation)
        online = "OL" in raw_status and not raw_status.intersection({"OB", "CAL"})
        if online and "CHRG" in raw_status and "DISCHRG" not in raw_status:
            # Charger voltage is not open-circuit battery voltage, so the
            # voltage model invents a high SoC and runtime while recharging.
            # The UPS charge counter is the only direct estimate available in
            # this state; runtime becomes meaningful again after mains loss.
            charge_percent = observation.battery_pct
            runtime_seconds = None
        elif online:
            charge_percent = observation.battery_pct
        metrics: dict[str, object] = {
            "ups.status": publication.virtual_status_token,
            "battery.runtime": runtime_seconds,
            # This custom NUT field keeps the estimate available to every
            # lightweight client without teaching them to parse telemetry.
            # Use zero outside a usable estimate because this dummy-ups build
            # does not reliably clear a previously populated custom variable.
            "battery.recharge.runtime": (
                0 if recharge_eta_seconds is None else recharge_eta_seconds
            ),
            "battery.charge": charge_percent,
            "battery.voltage": observation.battery_voltage_v,
            "ups.load": observation.load_percent,
            "input.voltage": observation.input_voltage_v,
            "battery.load_sag.coefficient_v_per_load_percent": snapshot.ir_k_v_per_pp,
            "ups.raw.status": publication.raw_status,
            "ups.raw.lb_observed": publication.raw_lb_observed,
            "ups.safety.lb_source": (
                "none"
                if publication.virtual_lb_source is None
                else publication.virtual_lb_source.value
            ),
            "ups.safety.event_class": publication.event_class.value,
            "ups.safety.freshness": "fresh",
            "ups.safety.failure_reason": "none",
        }
        # dummy-ups keeps omitted variables in memory. Publishing an empty
        # value is its protocol for deleting a metric that no longer applies.
        return metrics

    def _freshness_locked(self, now: float) -> PublicationFreshness:
        with self._diagnostics_lock:
            last_error = _bounded_text(self._last_error)
        return self._freshness_tracker.evaluate(
            now,
            last_error=last_error,
            has_current_publication=self._last_publication is not None,
        )

    def _mark_publication_failed(self, error: BaseException) -> None:
        self.record_channel_error("poll", error)
        self._freshness_tracker.mark_stale(fail_safe_active=False)
        if self._on_fatal is not None:
            try:
                self._on_fatal()
            except Exception:
                logger.exception("Fatal publication callback failed")
        try:
            _run_with_deadline(
                self._invalidate_output_locked,
                deadline_s=min(self._publication_deadline_s, INVALIDATION_DEADLINE_SEC),
                operation_name="publication invalidation",
            )
        except (OSError, SafetyPublicationError) as cleanup_error:
            self.record_channel_error("poll", cleanup_error)

    def _refresh_error_locked(self) -> None:
        self._last_error = next(
            (
                value
                for value in (
                    self._poll_error,
                    self._storage_error,
                )
                if value is not None
            ),
            None,
        )

    def _invalidate_output_locked(self) -> None:
        path = self.virtual_ups_path
        if path.is_symlink():
            raise OSError("cannot invalidate symlinked virtual UPS output")
        if not path.exists():
            return
        if not path.is_file():
            raise OSError("cannot invalidate non-regular virtual UPS output")
        path.unlink()
        directory_fd = os.open(
            path.parent,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


def _nut_value(value: object) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("NUT metric must be finite")
        return format(value, ".9g")
    text = " ".join(str(value).replace(":", " ").split())
    if not text:
        raise ValueError("NUT metric must not be empty")
    return text[:MAX_NUT_VALUE_TEXT]


def _write_with_deadline(
    path: Path,
    text: str,
    *,
    deadline_s: float,
    before_replace: Callable[[], None] | None = None,
) -> None:
    """Bound the synchronous publication path on the poll thread."""
    _run_with_deadline(
        lambda: _atomic_write_text(
            path,
            text,
            mode=0o644,
            byte_limit=MAX_VIRTUAL_UPS_BYTES,
            **({"before_replace": before_replace} if before_replace is not None else {}),
        ),
        deadline_s=deadline_s,
        operation_name="publication write",
    )


def _fail_safe_payload(reason: str) -> str:
    metrics = {
        "ups.status": NUT_STATUS_LOW_BATTERY,
        "battery.runtime": 0,
        "battery.charge": 0,
        "battery.recharge.runtime": 0,
        "battery.voltage": None,
        "ups.load": None,
        "input.voltage": None,
        "battery.load_sag.coefficient_v_per_load_percent": "none",
        "ups.raw.status": "none",
        "ups.raw.lb_observed": "none",
        "ups.safety.lb_source": "telemetry_loss",
        "ups.safety.event_class": "none",
        "ups.safety.freshness": "stale_failed",
        "ups.safety.failure_reason": reason,
    }
    return "".join(
        f"{key}: {_nut_value(value) if value is not None else ''}\n"
        for key, value in metrics.items()
    )


def _existing_file_age_s(path: Path) -> float | None:
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return None
    return max(0.0, age) if math.isfinite(age) else None


def _bounded_text(value: object) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text[:MAX_NUT_VALUE_TEXT] or None


def _bounded_error(error: BaseException | str) -> str:
    if isinstance(error, BaseException):
        return f"{type(error).__name__}: {_bounded_text(error) or 'operation failed'}"[
            :MAX_NUT_VALUE_TEXT
        ]
    return _bounded_text(error) or "operation failed"
