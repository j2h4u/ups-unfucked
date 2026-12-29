"""Composition root and one-second safety publication loop."""

import argparse
import logging
import math
import signal
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Protocol, assert_never

from src.adapters.model_owner import ModelOwner
from src.adapters.nut_self_test import run_quick_self_test as _run_quick_self_test
from src.adapters.nut_self_test import supports_endpoint
from src.adapters.nut_telemetry import NutTelemetry
from src.application.model_port import ModelSnapshotPort
from src.application.ports import PhysicalTelemetryPort
from src.application.publication_freshness import (
    MIN_TELEMETRY_LOSS_GRACE_S,
    publication_grace_s,
    telemetry_loss_grace_s,
)
from src.application.publication_gate import (
    AwaitingPublication,
    ConfirmedPublication,
    New,
    PublicationGate,
    Stopped,
    allows,
    confirm,
)
from src.application.runtime_errors import RuntimeErrorBoundary
from src.application.safety import (
    RawLowConfirmation,
    SafetyCalculation,
    SafetyInputs,
    SafetyPublication,
    calculate_safety,
    conservative_safety_kind,
)
from src.application.self_test_attribution import SelfTestAttribution
from src.domain.recharge import recharge_eligible
from src.domain.values import (
    BlackoutKind,
    FrozenModelSnapshot,
    PhysicalObservation,
)
from src.ema_filter import EMAFilter
from src.latch_storage import LatchCheckpoint
from src.monitor_config import Config, ConfigError, configure_logging
from src.nut_client import NUTClient
from src.runtime_repository import RuntimeRepository as MemoryRepository
from src.sampler_handoff import Acquisition as _Acquisition
from src.sampler_handoff import Invalid as _Invalid
from src.sampler_handoff import (
    InvalidObservationBoundary,
    SamplerHandoff,
    normalize_invalid,
)
from src.sampler_handoff import Missing as _Missing
from src.sampler_handoff import Valid as _Valid
from src.self_test_dispatch import SelfTestDispatch, record_due_self_test
from src.virtual_ups_exporter import (
    PollPublicationContext,
    SafetyPublicationError,
    VirtualUpsExporter,
)

try:
    from systemd.daemon import notify as sd_notify  # pyright: ignore[reportMissingImports]
except ImportError:

    def sd_notify(_status: str) -> bool:
        return False


logger = logging.getLogger("ups-battery-monitor")


class PollPublisher(Protocol):
    def publish(self, context: PollPublicationContext) -> SafetyPublication: ...

    def record_channel_error(self, channel: str, error: BaseException | str) -> None: ...

    def clear_channel_error(self, channel: str) -> None: ...

    def invalidate_output(self) -> None: ...

    def note_poll_interruption(self, observation: PhysicalObservation | None = None) -> None: ...

    def note_recharge_boundary(self) -> None: ...

    def handle_poll_failure(
        self,
        error: BaseException,
        *,
        now: float | None = None,
        invalidate_reserve: bool = False,
        observation: PhysicalObservation | None = None,
    ) -> object: ...

    @property
    def watchdog_healthy(self) -> bool: ...


class RuntimeRepository(Protocol):
    def start(self) -> None: ...

    def stop(self) -> None: ...

    def observe(
        self, observation: PhysicalObservation, kind: BlackoutKind, generation: int, valid: bool
    ) -> None: ...

    @property
    def learning_allowed(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class PollResult:
    observation: PhysicalObservation
    snapshot: FrozenModelSnapshot
    calculation: SafetyCalculation
    publication: SafetyPublication


@dataclass(frozen=True, slots=True)
class RuntimeDependencies:
    """Composition-only dependencies for the safety daemon."""

    telemetry: PhysicalTelemetryPort
    model: ModelSnapshotPort
    publisher: PollPublisher
    repository: RuntimeRepository


@dataclass(frozen=True, slots=True)
class RuntimeClocks:
    monotonic: Callable[[], float] = time.monotonic
    sleep: Callable[[float], None] = time.sleep
    notify: Callable[[str], object] = sd_notify


class MonitorDaemon:
    """Orchestrate one immutable-snapshot safety poll at a fixed cadence."""

    def __init__(
        self,
        config: Config,
        dependencies: RuntimeDependencies,
        *,
        ema_filter: EMAFilter | None = None,
        clocks: RuntimeClocks = RuntimeClocks(),
        checkpoint: LatchCheckpoint | None = None,
    ) -> None:
        self.config = config
        self._telemetry = dependencies.telemetry
        self._model = dependencies.model
        self._publisher = dependencies.publisher
        self._repository = dependencies.repository
        self._ema = ema_filter or EMAFilter(
            window_sec=config.ema_window_sec,
            poll_interval_sec=config.polling_interval,
        )
        self._monotonic_clock = clocks.monotonic
        self._sleeper = clocks.sleep
        self._notifier = clocks.notify
        self._checkpoint = checkpoint or LatchCheckpoint(None)
        self._latch = self._checkpoint.initial
        self._raw_low = RawLowConfirmation()
        self._running: bool | None = None
        self._closed = False
        self._poll_unavailable: bool | None = None
        self._last_self_test_check_date: date | None = None
        self._first_valid_observation_monotonic_ns: int | None = None
        self._attribution = SelfTestAttribution()
        self._self_test_dispatch = SelfTestDispatch(self._monotonic_clock)
        self._poll_generation = 0
        self._gate: PublicationGate = New()
        self._stop_requested = False
        self._sampler = SamplerHandoff(
            self._acquire,
            lambda: bool(self._running and not self._stop_requested),
            (lambda: self._monotonic_clock(), lambda delay: self._sleeper(delay)),
            float(config.polling_interval),
            self._self_test_dispatch.lock,
        )

    def start(self) -> None:
        if self._running is not None:
            return
        self._running = True
        self._repository.start()

    def _acquire(self) -> _Acquisition:
        started = self._monotonic_clock()
        with self._self_test_dispatch.lock:
            self._poll_generation += 1
            generation = self._poll_generation
            if not isinstance(self._gate, Stopped):
                self._gate = New()
        try:
            observation = self._telemetry.read()
        except (OSError, ConnectionError, TimeoutError, ValueError, RuntimeErrorBoundary) as error:
            self._reset_acquisition()
            return _Missing(generation, error)
        observed_at = self._monotonic_clock()
        self._collect_self_test_result()
        physical_kind = self._classify_physical_observation(observation)
        if physical_kind != BlackoutKind.ONLINE:
            self._first_valid_observation_monotonic_ns = None
        try:
            _validate_observation(observation)
        except RuntimeErrorBoundary as error:
            invalid = InvalidObservationBoundary(
                error,
                observation=observation,
                physical_kind=physical_kind,
            )
            self._reset_acquisition()
            self._retain_invalid_observation(invalid, generation)
            return _Invalid(generation, invalid)
        if (
            physical_kind == BlackoutKind.ONLINE
            and self._first_valid_observation_monotonic_ns is None
        ):
            self._first_valid_observation_monotonic_ns = observation.monotonic_ns
        with self._self_test_dispatch.lock:
            if not isinstance(self._gate, Stopped):
                self._gate = AwaitingPublication(generation)
        self._retain_observation(observation, physical_kind, generation=generation)
        try:
            snapshot = self._model.current_snapshot()
            return self._calculate(
                generation, observation, snapshot, physical_kind, (started, observed_at)
            )
        except (OSError, ConnectionError, TimeoutError, ValueError, RuntimeErrorBoundary) as error:
            self._reset_acquisition()
            return _Missing(generation, error)

    def _calculate(
        self,
        generation: int,
        observation: PhysicalObservation,
        snapshot: FrozenModelSnapshot,
        physical_kind: BlackoutKind,
        timing: tuple[float, float],
    ) -> _Valid:
        started, observed_at = timing
        voltage = observation.battery_voltage_v
        load = observation.load_percent
        assert voltage is not None and load is not None
        self._ema.add_sample(voltage, load)
        filtered_voltage = self._ema.voltage
        filtered_load = self._ema.load
        if filtered_voltage is None or filtered_load is None:
            raise RuntimeErrorBoundary("EMA did not produce a complete safety input")

        safety_kind = conservative_safety_kind(physical_kind)
        calculation = calculate_safety(
            inputs=SafetyInputs(
                voltage_v=filtered_voltage,
                load_percent=filtered_load,
                blackout_kind=safety_kind,
                shutdown_threshold_minutes=self.config.shutdown_minutes,
                previous_latch=self._latch,
            ),
            snapshot=snapshot,
        )
        raw = calculate_safety(
            inputs=SafetyInputs(voltage, load, safety_kind, self.config.shutdown_minutes),
            snapshot=snapshot,
        )
        confirmation_time = (
            observed_at if raw.next_latch.virtual_lb and not self._latch.virtual_lb else 0.0
        )
        selected = self._raw_low.select(calculation, raw, self._latch, confirmation_time)
        if selected is raw and selected is not calculation:
            logger.warning("Sustained raw reserve crossed the safety threshold")
        calculation = selected
        self._latch = calculation.next_latch
        context = PollPublicationContext(
            observation=observation,
            snapshot=snapshot,
            calculation=calculation,
            poll_latency_ms=max(0.0, (self._monotonic_clock() - started) * 1000.0),
            shutdown_threshold_minutes=self.config.shutdown_minutes,
            observed_at_monotonic=observed_at,
        )
        return _Valid(generation, context)

    def _publish(self, item: _Valid) -> PollResult:
        context = item.context
        publication = self._publisher.publish(context)
        self._publisher.clear_channel_error("poll")
        if self._poll_unavailable is not False:
            logger.info(
                "UPS_POLL_EDGE=recovery %s",
                "Safety poll recovered" if self._poll_unavailable else "Safety poll ready",
            )
            self._poll_unavailable = False

        expiry = self._publication_expiry(context)
        with self._self_test_dispatch.lock:
            state = self._gate
            if (
                not self._stop_requested
                and isinstance(state, AwaitingPublication)
                and state.generation == item.generation
            ):
                self._gate = confirm(state, expiry)
        if not self._stop_requested:
            self._checkpoint.save_if_changed(context.calculation.next_latch)
        return PollResult(context.observation, context.snapshot, context.calculation, publication)

    def _publication_expiry(self, context: PollPublicationContext) -> float:
        grace = max(
            MIN_TELEMETRY_LOSS_GRACE_S,
            publication_grace_s(
                context,
                telemetry_loss_grace_s(
                    shutdown_minutes=self.config.shutdown_minutes,
                    nut_timeout_s=self.config.nut_timeout,
                    polling_interval_s=self.config.polling_interval,
                ),
            ),
        )
        observed = context.observed_at_monotonic
        assert observed is not None
        return observed + grace

    def _confirmed(self, generation: int) -> bool:
        with self._self_test_dispatch.lock:
            state = self._gate
            return (
                not self._stop_requested
                and isinstance(state, ConfirmedPublication)
                and allows(state, generation, self._monotonic_clock())
            )

    def _reset_acquisition(self) -> None:
        with self._self_test_dispatch.lock:
            if not isinstance(self._gate, Stopped):
                self._gate = New()
        self._self_test_dispatch.revoke()
        self._attribution.discontinuity()
        self._raw_low.reset()
        self._first_valid_observation_monotonic_ns = None

    def _retain_observation(
        self,
        observation: PhysicalObservation,
        physical_kind: BlackoutKind,
        *,
        valid: bool = True,
        generation: int | None = None,
    ) -> None:
        if not self._stop_requested:
            self._repository.observe(
                observation, physical_kind, generation or self._poll_generation, valid
            )

    def _maybe_run_quick_self_test(
        self,
        observation: PhysicalObservation,
        physical_kind: BlackoutKind,
        generation: int,
        valid: bool,
        activity: tuple[datetime | None, Callable[[datetime], None]],
    ) -> bool:
        """Try the quick test at most once per UTC day, without touching safety."""
        with self._self_test_dispatch.lock:
            state = self._gate
            if (
                isinstance(state, AwaitingPublication)
                and state.generation == generation
                and self._running
                and not self._stop_requested
            ):
                return False
        if (
            not self._self_test_allowed(generation)
            or not valid
            or physical_kind != BlackoutKind.ONLINE
        ):
            return True
        latest_activity, record_attempt = activity
        now = _utc(observation.wall_time_utc)
        check_date = now.date()
        if (
            not self._self_test_horizon_elapsed(observation)
            or self._self_test_dispatch.in_flight
            or observation.battery_pct != 100.0
            or self._last_self_test_check_date == check_date
        ):
            return True
        due = record_due_self_test(
            supports_endpoint(self.config.ups_name, self.config.nut_host, self.config.nut_port),
            now,
            latest_activity,
            record_attempt,
            lambda: self._self_test_allowed(generation),
        )
        if not self._self_test_allowed(generation):
            return True
        self._last_self_test_check_date = check_date
        if not due or not self._self_test_allowed(generation):
            return True
        self._self_test_dispatch.start(
            lambda: _run_quick_self_test(
                lambda: self._self_test_dispatch.admit(lambda: self._self_test_allowed(generation))
            ),
        )
        return True

    def _collect_self_test_result(self) -> None:
        completed = self._self_test_dispatch.collect()
        if completed is not None:
            self._attribution.success(completed)

    def _self_test_allowed(self, generation: int) -> bool:
        return (
            self._running is True
            and not self._stop_requested
            and generation == self._poll_generation
            and self._confirmed(generation)
            and self._repository.learning_allowed
        )

    def _self_test_horizon_elapsed(self, observation: PhysicalObservation) -> bool:
        first = self._first_valid_observation_monotonic_ns
        if first is None:
            return False
        horizon_ns = self.config.ema_window_sec * 1_000_000_000
        return observation.monotonic_ns - first >= horizon_ns

    def _classify_physical_observation(self, observation: PhysicalObservation) -> BlackoutKind:
        kind, revoke = self._attribution.observe(observation)
        if revoke:
            self._self_test_dispatch.revoke()
        return kind

    def run(self) -> None:
        """Poll once per monotonic second; secondary failures never create a second path."""
        primary: BaseException | None = None
        try:
            self.start()
            self._sampler.start()
            self._publication_loop()
        except BaseException as error:
            primary = error
            raise
        finally:
            try:
                self.shutdown()
            except BaseException as cleanup_error:
                if primary is None:
                    raise
                primary.add_note(f"Shutdown cleanup failed: {cleanup_error}")

    def _publication_loop(self) -> None:
        ready_sent = False
        while self._running and not self._stop_requested:
            self._sampler.wait()
            if self._stop_requested or not self._running:
                break
            item, interrupted, observation, recharge_boundary = self._sampler.take()
            if item is None:
                continue
            if recharge_boundary:
                self._publisher.note_recharge_boundary()
            if interrupted and (isinstance(item, _Valid) or observation is not None):
                self._publisher.note_poll_interruption(observation)
            keep_running, published = self._process_acquisition(item)
            if not keep_running:
                break
            with self._self_test_dispatch.lock:
                current = self._sampler.pending is None
            if published or (current and not isinstance(item, _Valid)):
                ready_sent = self._notify_iteration(published, ready_sent)

    def _notify_iteration(self, published: bool, ready_sent: bool) -> bool:
        if self._running and not self._stop_requested and published and not ready_sent:
            ready_sent = bool(self._notifier("READY=1"))
        if self._running and not self._stop_requested and self._publisher.watchdog_healthy:
            self._notifier("WATCHDOG=1")
        return ready_sent

    def _process_acquisition(self, item: _Acquisition) -> tuple[bool, bool]:
        with self._self_test_dispatch.lock:
            pending = self._sampler.pending
            if self._stop_requested:
                return True, False
            superseded = (
                pending is not None
                and pending.generation > item.generation
                and (not isinstance(item, _Invalid) or isinstance(pending, _Valid))
            )
        if superseded:
            self._note_superseded(item)
            return True, False
        if isinstance(item, _Valid):
            try:
                self._publish(item)
                return True, (
                    not self._stop_requested
                    and self._monotonic_clock() < self._publication_expiry(item.context)
                    and self._publisher.watchdog_healthy
                )
            except SafetyPublicationError as exc:
                self._handle_publication_failure(exc)
                raise
            except (
                OSError,
                ConnectionError,
                TimeoutError,
                ValueError,
                RuntimeErrorBoundary,
            ) as exc:
                return self._handle_poll_failure(exc)
        if isinstance(item, _Invalid):
            return self._handle_poll_failure(item.error)
        if isinstance(item, _Missing):
            if isinstance(
                item.error,
                (OSError, ConnectionError, TimeoutError, ValueError, RuntimeErrorBoundary),
            ):
                return self._handle_poll_failure(item.error)
            raise item.error
        assert_never(item)

    def _note_superseded(self, item: _Acquisition) -> None:
        if isinstance(item, _Valid) and not recharge_eligible(item.context.observation):
            self._publisher.note_recharge_boundary()
        elif isinstance(item, (_Invalid, _Missing)):
            self._publisher.note_poll_interruption(
                item.error.observation if isinstance(item, _Invalid) else None
            )

    def _handle_poll_failure(self, error: BaseException) -> tuple[bool, bool]:
        self._poll_unavailable = True
        self._publisher.record_channel_error("poll", error)
        logger.warning(
            "UPS_POLL_EDGE=loss Safety poll unavailable: %s",
            error,
            extra={"event_type": "poll_unavailable"},
        )
        try:
            self._publisher.handle_poll_failure(
                error,
                now=self._monotonic_clock(),
                invalidate_reserve=isinstance(error, InvalidObservationBoundary),
                observation=error.observation
                if isinstance(error, InvalidObservationBoundary)
                else None,
            )
        except SafetyPublicationError as publication_error:
            self._handle_publication_failure(publication_error, fail_safe=True)
            raise
        return True, False

    def _retain_invalid_observation(
        self, error: InvalidObservationBoundary, generation: int
    ) -> None:
        observation, kind = normalize_invalid(error)
        self._retain_observation(observation, kind, valid=False, generation=generation)

    def _handle_publication_failure(
        self,
        error: SafetyPublicationError,
        *,
        fail_safe: bool = False,
    ) -> None:
        self._publisher.record_channel_error("poll", error)
        self.request_stop()
        try:
            self._publisher.invalidate_output()
        except (OSError, SafetyPublicationError) as cleanup_error:
            logger.critical(
                "Safety output invalidation failed: %s",
                cleanup_error,
                exc_info=True,
            )
        event_type = "safety_fail_safe_failed" if fail_safe else "safety_publication_failed"
        logger.critical(
            "Safety publication failed; watchdog will not be refreshed: %s",
            error,
            exc_info=True,
            extra={"event_type": event_type},
        )

    def request_stop(self) -> None:
        self._stop_requested = True
        with self._self_test_dispatch.lock:
            self._running = False
            self._gate = Stopped()
            self._self_test_dispatch.revoke()
        self._sampler.wake()

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.request_stop()
        shutdown_error = self._shutdown_components()
        if shutdown_error is not None:
            raise shutdown_error

    def _shutdown_components(self) -> BaseException | None:
        """Attempt every cleanup step and return the first cleanup failure."""
        first_error: BaseException | None = None
        steps = (
            ("Sampler", self._sampler.join),
            ("Repository", self._repository.stop),
            ("Shutdown notification", lambda: self._notifier("STOPPING=1")),
        )
        for label, action in steps:
            try:
                action()
            except BaseException as error:
                if first_error is not None:
                    logger.error("Additional shutdown cleanup failed: %s", error, exc_info=True)
                else:
                    first_error = error
                logger.error("%s shutdown failed", label, exc_info=True)
        return first_error


def build_daemon(
    config: Config,
    *,
    virtual_ups_path: Path,
) -> MonitorDaemon:
    """Wire the safety loop and direct raw-telemetry side channel."""
    publication_age_s = telemetry_loss_grace_s(
        shutdown_minutes=config.shutdown_minutes,
        nut_timeout_s=config.nut_timeout,
        polling_interval_s=config.polling_interval,
    )
    config.model_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    model = ModelOwner.open_runtime(
        config.model_dir / "model.json",
        rated_capacity_ah=config.capacity_ah,
    )
    try:
        exporter = VirtualUpsExporter(
            virtual_ups_path=virtual_ups_path,
            max_publication_age_s=publication_age_s,
        )
        repository = MemoryRepository(
            config,
            model,
            on_error=lambda error: exporter.record_channel_error("storage", error),
            clear_error=lambda: exporter.clear_channel_error("storage"),
            restore_recharge=exporter.restore_recharge_start,
        )
        client = NUTClient(
            host=config.nut_host,
            port=config.nut_port,
            timeout=config.nut_timeout,
            ups_name=config.ups_name,
        )
        daemon = MonitorDaemon(
            config,
            RuntimeDependencies(
                telemetry=NutTelemetry(client),
                model=model,
                publisher=exporter,
                repository=repository,
            ),
            checkpoint=LatchCheckpoint(
                virtual_ups_path.with_name(virtual_ups_path.name + ".latch"),
                deadline_s=config.polling_interval / 2,
            ),
        )
        exporter.set_fatal_callback(daemon.request_stop)
        repository.set_self_test_callback(daemon._maybe_run_quick_self_test)
        return daemon
    except BaseException:
        model.close()
        raise


def parse_args(args: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="UPS battery safety monitor")
    parser.add_argument(
        "--virtual-ups-path",
        type=Path,
        default=Path("/run/ups-battery-monitor/ups-virtual.dev"),
    )
    return parser.parse_args(args)


def main() -> None:
    configure_logging()
    arguments = parse_args()
    try:
        config = Config()
        daemon = build_daemon(
            config,
            virtual_ups_path=arguments.virtual_ups_path,
        )
    except (ConfigError, OSError, RuntimeError, ValueError) as exc:
        logger.critical("Monitor startup failed: %s", exc, exc_info=True)
        raise SystemExit(1) from exc

    def stop(_signum: int, _frame: object) -> None:
        daemon._stop_requested = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    daemon.run()


def _validate_observation(observation: PhysicalObservation) -> None:
    voltage = observation.battery_voltage_v
    load = observation.load_percent
    if voltage is None or not math.isfinite(voltage) or voltage <= 0.0:
        raise RuntimeErrorBoundary("battery voltage is missing or invalid")
    if load is None or not math.isfinite(load) or not 0.0 <= load <= 100.0:
        raise RuntimeErrorBoundary("UPS load is missing or invalid")


def _utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


if __name__ == "__main__":
    main()
