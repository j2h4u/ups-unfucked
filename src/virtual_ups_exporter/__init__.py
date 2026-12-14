"""Atomic virtual-UPS safety publication."""

from __future__ import annotations

import logging
import math
import os
import signal
import stat
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Callable

from src.application.publication_freshness import (
    MIN_TELEMETRY_LOSS_GRACE_S,
    PublicationFreshness,
    PublicationFreshnessState,
    PublicationFreshnessTracker,
)
from src.application.safety import SafetyCalculation, SafetyPublication
from src.domain.safety_policy import SAFETY_LB_FLOOR_MINUTES, validate_shutdown_threshold_minutes
from src.domain.values import (
    BlackoutKind,
    FrozenModelSnapshot,
    PhysicalObservation,
)
from src.virtual_ups_exporter.atomic_publication_cleanup import cleanup_atomic_publication

MAX_VIRTUAL_UPS_BYTES = 16 * 1024
MAX_NUT_VALUE_TEXT = 512
# Standalone exporter default; the composition root derives the production
# value from shutdown policy and NUT transport timing.
MAX_PUBLICATION_AGE_SEC = MIN_TELEMETRY_LOSS_GRACE_S
# A sub-second alarm produced false failures when the host was briefly under
# memory or scheduler pressure.  The systemd watchdog remains the outer safety
# boundary; this only prevents a genuinely stuck filesystem call from hanging
# until then.
PUBLICATION_DEADLINE_SEC = 10.0
# The UPS reports charge in whole percentage points. Waiting for two steps
# halves the quantization error before presenting a necessarily approximate ETA.
RECHARGE_ETA_MIN_GAIN_PERCENT = 2.0
logger = logging.getLogger(__name__)


class SafetyPublicationError(RuntimeError):
    """The complete virtual safety state could not be published atomically."""


@dataclass(frozen=True, slots=True)
class PollPublicationContext:
    observation: PhysicalObservation
    snapshot: FrozenModelSnapshot
    calculation: SafetyCalculation
    poll_latency_ms: float
    shutdown_threshold_minutes: int = 5


def _publication_grace_s(context: PollPublicationContext, baseline_s: float) -> float:
    observation = context.observation
    status = set(observation.raw_status.split())
    runtime = context.calculation.runtime_minutes
    model = context.snapshot
    fallback_s = baseline_s
    if context.calculation.event_class != BlackoutKind.ONLINE and math.isfinite(runtime):
        threshold = (
            context.shutdown_threshold_minutes
            if context.calculation.event_class == BlackoutKind.BLACKOUT_REAL
            else SAFETY_LB_FLOOR_MINUTES
        )
        fallback_s = min(baseline_s, max(0.0, (runtime - threshold) * 60.0))
    values = (observation.battery_voltage_v, observation.load_percent, observation.battery_pct)
    if any(value is None or not math.isfinite(value) for value in values):
        return fallback_s
    assert observation.battery_voltage_v is not None
    assert observation.load_percent is not None
    assert observation.battery_pct is not None
    if not (
        observation.battery_voltage_v > 0
        and 0 < observation.load_percent <= 100
        and 0 <= observation.battery_pct <= 100
        and math.isfinite(runtime)
        and runtime > 0
        and all(
            math.isfinite(value) and value > 0
            for value in (
                model.rated_capacity_ah,
                model.nominal_voltage_v,
                model.nominal_power_watts,
                model.peukert_exponent,
            )
        )
        and math.isfinite(model.ir_k_v_per_pp)
        and math.isfinite(model.ir_reference_load_percent)
    ):
        return fallback_s
    online = (
        context.calculation.event_class == BlackoutKind.ONLINE
        and status == {"OL"}
        and observation.battery_pct == 100
    )
    outage = (
        context.calculation.event_class == BlackoutKind.BLACKOUT_REAL
        and "OB" in status
        and status <= {"OB", "DISCHRG"}
    )
    if not online and not outage:
        return fallback_s
    surplus_s = max(0.0, (runtime - context.shutdown_threshold_minutes) * 60.0)
    cap_s = (context.shutdown_threshold_minutes - SAFETY_LB_FLOOR_MINUTES) * 60.0
    grace_s = min(cap_s, max(baseline_s, surplus_s / 4.0))
    return min(grace_s, surplus_s) if outage else grace_s


@dataclass(slots=True)
class RechargeEtaEstimator:
    """Estimate time to full from the observed slope of this recharge."""

    _started_at: datetime | None = None
    _started_percent: float | None = None

    def estimate_seconds(self, observation: PhysicalObservation) -> int | None:
        raw_status = set(observation.raw_status.split())
        percent = observation.battery_pct
        if (
            "OL" not in raw_status
            or "CHRG" not in raw_status
            or raw_status.intersection({"OB", "CAL"})
            or percent is None
            or percent >= 100.0
        ):
            self.reset()
            return None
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
        self._staged: PollPublicationContext | None = None
        self._last_publication: SafetyPublication | None = None
        self._last_error: str | None = None
        self._poll_error: str | None = None
        self._storage_error: str | None = None
        self._freshness_tracker = PublicationFreshnessTracker(
            initial_monotonic=self._monotonic_clock(),
            initial_file_age_s=_existing_file_age_s(self.virtual_ups_path),
            max_age_s=self._max_publication_age_s,
        )
        self._recharge_eta = RechargeEtaEstimator(
            recharge_start.wall_time_utc if recharge_start is not None else None,
            recharge_start.battery_pct if recharge_start is not None else None,
        )
        self._first_recharge_observation: PhysicalObservation | None = None
        self._recharge_restore_allowed = True
        self._pending_recharge_restore: tuple[PhysicalObservation, PhysicalObservation] | None = (
            None
        )

    def restore_recharge_start(self, start: PhysicalObservation, last: PhysicalObservation) -> None:
        """Restore an archived charge only if it joins the current charge."""
        with self._lock:
            if self._recharge_restore_allowed:
                self._pending_recharge_restore = (start, last)
                self._restore_recharge_if_contiguous()

    def _restore_recharge_if_contiguous(self) -> None:
        first = self._first_recharge_observation
        if first is None or self._pending_recharge_restore is None:
            return
        start, last = self._pending_recharge_restore
        self._pending_recharge_restore = None
        self._recharge_restore_allowed = False
        if first.battery_pct is None or last.battery_pct is None or start.battery_pct is None:
            return
        if (
            (first.wall_time_utc.replace(microsecond=0) - last.wall_time_utc).total_seconds() == 1
            and first.battery_pct >= last.battery_pct
            and first.battery_pct >= start.battery_pct
        ):
            self._recharge_eta = RechargeEtaEstimator(start.wall_time_utc, start.battery_pct)

    def _observe_recharge_for_restore(self, observation: PhysicalObservation) -> None:
        if not self._recharge_restore_allowed:
            return
        status = set(observation.raw_status.split())
        pct = observation.battery_pct
        first = self._first_recharge_observation
        if (
            not {"OL", "CHRG"} <= status
            or status.intersection({"OB", "CAL"})
            or pct is None
            or pct >= 100.0
        ):
            self._recharge_restore_allowed = False
        elif first is not None and first.battery_pct is not None and pct < first.battery_pct:
            self._recharge_restore_allowed = False
        elif first is None:
            self._first_recharge_observation = observation
        if not self._recharge_restore_allowed:
            self._pending_recharge_restore = None
        self._restore_recharge_if_contiguous()

    def stage(self, context: PollPublicationContext) -> None:
        """Freeze the physical/model context consumed by the next publication."""
        if not math.isfinite(context.poll_latency_ms) or context.poll_latency_ms < 0.0:
            raise ValueError("poll_latency_ms must be finite and non-negative")
        validate_shutdown_threshold_minutes(context.shutdown_threshold_minutes)
        with self._lock:
            self._staged = context

    def publish(self, publication: SafetyPublication) -> None:
        """Atomically replace the dummy-ups device file for one complete poll."""
        with self._lock:
            context = self._staged
            if context is None:
                raise SafetyPublicationError("safety publication has no staged physical context")
            try:
                self._validate_publication(context, publication)
                metrics = self._virtual_metrics(context, publication)
                payload = "".join(
                    f"{key}: {_nut_value(value) if value is not None else ''}\n"
                    for key, value in metrics.items()
                )
                _write_with_deadline(
                    self.virtual_ups_path,
                    payload,
                    mode=0o644,
                    byte_limit=MAX_VIRTUAL_UPS_BYTES,
                    deadline_s=self._publication_deadline_s,
                )
            except (OSError, ValueError, SafetyPublicationError) as exc:
                self._mark_publication_failed(exc)
                if isinstance(exc, SafetyPublicationError):
                    raise
                raise SafetyPublicationError(
                    f"virtual UPS publication failed: {self._last_error}"
                ) from exc
            self._last_publication = publication
            self._poll_error = None
            self._refresh_error_locked()
            self._freshness_tracker.record_success(
                self._monotonic_clock(),
                max_age_s=max(
                    MIN_TELEMETRY_LOSS_GRACE_S,
                    _publication_grace_s(context, self._max_publication_age_s),
                ),
            )
            self._staged = None

    def handle_poll_failure(
        self,
        error: BaseException,
        *,
        now: float | None = None,
        invalidate_reserve: bool = False,
    ) -> PublicationFreshness:
        """Apply grace then publish explicit low-battery fail-safe output."""
        with self._lock:
            self._recharge_restore_allowed = False
            self._pending_recharge_restore = None
            self._poll_error = _bounded_error(error)
            self._refresh_error_locked()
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
            if publication is not None and "LB" in publication.virtual_status_token.split():
                if freshness.state == PublicationFreshnessState.STALE_FAILED:
                    self._recharge_eta.reset()
                return freshness
            if self._freshness_tracker.fail_safe_active:
                return freshness
            if freshness.state == PublicationFreshnessState.TEMPORARILY_UNAVAILABLE:
                return freshness
            self._recharge_eta.reset()
            if not self._freshness_tracker.has_prior_publication and self._last_publication is None:
                # An unavailable NUT endpoint cannot distinguish an upsd
                # restart from a simultaneous blackout. Without one current
                # physical observation, keep the output absent and retry in
                # this process; synthetic LB would create a false shutdown.
                self._freshness_tracker.mark_stale(fail_safe_active=False)
                self._staged = None
                return self._freshness_locked(self._monotonic_clock() if now is None else now)
            reason = freshness.reason or self._last_error or "poll unavailable"
            payload = _fail_safe_payload(reason)
            try:
                _write_with_deadline(
                    self.virtual_ups_path,
                    payload,
                    mode=0o644,
                    byte_limit=MAX_VIRTUAL_UPS_BYTES,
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
            self._staged = None
            return self._freshness_locked(self._monotonic_clock() if now is None else now)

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
        with self._lock:
            self._set_channel_error_locked(channel, _bounded_error(error))
            self._refresh_error_locked()

    def clear_channel_error(self, channel: str) -> None:
        """Clear only the named channel after its explicit recovery condition."""
        with self._lock:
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
                deadline_s=self._publication_deadline_s,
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
        self._observe_recharge_for_restore(observation)
        recharge_eta_seconds = self._recharge_eta.estimate_seconds(observation)
        online = "OL" in raw_status and not raw_status.intersection({"OB", "CAL"})
        if online and "CHRG" in raw_status:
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
        return self._freshness_tracker.evaluate(
            now,
            last_error=_bounded_text(self._last_error),
            has_current_publication=self._last_publication is not None,
        )

    def _mark_publication_failed(self, error: BaseException) -> None:
        self._poll_error = _bounded_error(error)
        self._refresh_error_locked()
        self._freshness_tracker.mark_stale(fail_safe_active=False)
        self._staged = None
        try:
            _run_with_deadline(
                self._invalidate_output_locked,
                deadline_s=self._publication_deadline_s,
                operation_name="publication invalidation",
            )
        except (OSError, SafetyPublicationError) as cleanup_error:
            self._poll_error = _bounded_error(cleanup_error)
            self._refresh_error_locked()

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

    @staticmethod
    def _validate_publication(
        context: PollPublicationContext,
        publication: SafetyPublication,
    ) -> None:
        calculation = context.calculation
        observation = context.observation
        if publication.virtual_status_token != calculation.virtual_status:
            raise SafetyPublicationError("publication status disagrees with staged calculation")
        if publication.modeled_runtime_minutes != calculation.runtime_minutes:
            raise SafetyPublicationError("publication runtime disagrees with staged calculation")
        if publication.raw_status != observation.raw_status:
            raise SafetyPublicationError("publication raw status disagrees with staged observation")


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


def _atomic_write_text(path: Path, text: str, *, mode: int, byte_limit: int) -> None:
    raw = text.encode("utf-8")
    if len(raw) > byte_limit:
        raise ValueError(f"publication exceeds {byte_limit} bytes")
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise OSError("publication target is a symlink")
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    descriptor: int | None = None
    temporary_identity: tuple[int, int] | None = None
    primary_error: BaseException | None = None
    try:
        descriptor = os.open(temporary, flags, 0o600)
        temporary_identity, validation_error = _inspect_publication_temporary(
            descriptor,
            temporary,
        )
        if validation_error is not None:
            raise validation_error
        os.fchmod(descriptor, mode)
        view = memoryview(raw)
        while view:
            written = os.write(descriptor, view)
            if written <= 0:
                raise OSError("short publication write")
            view = view[written:]
        os.fdatasync(descriptor)
        os.close(descriptor)
        descriptor = None
        os.replace(temporary, path)
        directory_fd = os.open(
            path.parent,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
        )
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        cleanup_atomic_publication(
            temporary,
            descriptor,
            temporary_identity,
            primary_error,
        )


def _inspect_publication_temporary(
    descriptor: int,
    temporary: Path,
) -> tuple[tuple[int, int] | None, OSError | None]:
    """Inspect both ownership views, retaining one exact identity if proven."""
    descriptor_identity: tuple[int, int] | None = None
    path_identity: tuple[int, int] | None = None
    first_error: OSError | None = None

    try:
        descriptor_stat = os.fstat(descriptor)
        if not stat.S_ISREG(descriptor_stat.st_mode):
            raise OSError("publication temporary descriptor is not a regular file")
        descriptor_identity = (descriptor_stat.st_dev, descriptor_stat.st_ino)
    except OSError as exc:
        first_error = exc

    try:
        opened_stat = os.lstat(temporary)
        if not stat.S_ISREG(opened_stat.st_mode):
            raise OSError("publication temporary target is not a regular file")
        path_identity = (opened_stat.st_dev, opened_stat.st_ino)
    except OSError as exc:
        if first_error is None:
            first_error = exc

    if (
        descriptor_identity is not None
        and path_identity is not None
        and descriptor_identity != path_identity
        and first_error is None
    ):
        first_error = OSError("publication temporary descriptor changed")

    identity = descriptor_identity if descriptor_identity is not None else path_identity
    return identity, first_error


def _write_with_deadline(
    path: Path,
    text: str,
    *,
    mode: int,
    byte_limit: int,
    deadline_s: float,
) -> None:
    """Bound the synchronous publication path on the poll thread."""
    _run_with_deadline(
        lambda: _atomic_write_text(path, text, mode=mode, byte_limit=byte_limit),
        deadline_s=deadline_s,
        operation_name="publication write",
    )


def _run_with_deadline(
    operation: Callable[[], None],
    *,
    deadline_s: float,
    operation_name: str,
) -> None:
    """Run one main-thread filesystem operation under a finite alarm boundary."""
    if threading.current_thread() is not threading.main_thread():
        raise SafetyPublicationError("bounded safety publication requires the process main thread")

    previous_handler = signal.getsignal(signal.SIGALRM)
    previous_timer: tuple[float, float] | None = None
    previous_timer_started_at: float | None = None
    handler_installed = False
    operation_completed = False
    restore_timer: tuple[float, float] | None = None
    deliver_expired_one_shot = False

    def timeout_handler(_signum: int, _frame: object) -> None:
        if operation_completed:
            return
        raise TimeoutError(f"{operation_name} exceeded {deadline_s:.3f}s deadline")

    try:
        signal.signal(signal.SIGALRM, timeout_handler)
        handler_installed = True
        previous_timer = signal.setitimer(signal.ITIMER_REAL, deadline_s)
        previous_timer_started_at = time.monotonic()
        operation()
        operation_completed = True
    finally:
        try:
            if previous_timer is not None and previous_timer_started_at is not None:
                elapsed_s = max(0.0, time.monotonic() - previous_timer_started_at)
                remaining_s, interval_s, expired_one_shot = _adjust_previous_timer(
                    previous_timer,
                    elapsed_s,
                )
                signal.setitimer(signal.ITIMER_REAL, 0.0)
                if expired_one_shot:
                    deliver_expired_one_shot = operation_completed
                elif remaining_s > 0.0:
                    restore_timer = (remaining_s, interval_s)
        finally:
            if handler_installed:
                signal.signal(signal.SIGALRM, previous_handler)
        if restore_timer is not None:
            signal.setitimer(signal.ITIMER_REAL, *restore_timer)
        if deliver_expired_one_shot:
            os.kill(os.getpid(), signal.SIGALRM)


def _adjust_previous_timer(
    previous_timer: tuple[float, float],
    elapsed_s: float,
) -> tuple[float, float, bool]:
    """Return the pre-existing timer's next deadline after elapsed inner work."""
    previous_remaining_s, previous_interval_s = previous_timer
    if previous_remaining_s <= 0.0:
        return 0.0, 0.0, False
    if previous_interval_s <= 0.0:
        if elapsed_s < previous_remaining_s:
            return previous_remaining_s - elapsed_s, 0.0, False
        return 0.0, 0.0, elapsed_s >= previous_remaining_s
    if elapsed_s < previous_remaining_s:
        return previous_remaining_s - elapsed_s, previous_interval_s, False

    elapsed_after_first = elapsed_s - previous_remaining_s
    remainder_s = elapsed_after_first % previous_interval_s
    next_remaining_s = (
        previous_interval_s if remainder_s <= 0.0 else previous_interval_s - remainder_s
    )
    return next_remaining_s, previous_interval_s, False


def _fail_safe_payload(reason: str) -> str:
    metrics = {
        "ups.status": "OB DISCHRG LB",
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
