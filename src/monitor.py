"""Composition root and one-second safety publication loop."""

import argparse
import logging
import math
import shlex
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Protocol

from src.adapters.model_owner import ModelOwner
from src.adapters.nut_telemetry import NutTelemetry
from src.adapters.telemetry_jsonl import TelemetryJsonlWriter
from src.adapters.telemetry_jsonl import read as read_telemetry
from src.application.errors import StoragePortError
from src.application.model_port import ModelSnapshotPort
from src.application.ports import CloseablePort, PhysicalTelemetryPort
from src.application.publication_freshness import telemetry_loss_grace_s
from src.application.runtime_errors import RuntimeErrorBoundary
from src.application.safety import (
    SafetyCalculation,
    SafetyInputs,
    SafetyLatch,
    SafetyPublication,
    calculate_safety,
    conservative_safety_kind,
    make_safety_publication,
)
from src.background_storage import BackgroundStorage, attempt_shutdown_step
from src.domain.lifecycle import classify_physical_observation
from src.domain.model_feedback import extract_ir_observation, propose_ir_cohort_feedback
from src.domain.time import utc_second
from src.domain.values import (
    BlackoutKind,
    FrozenModelSnapshot,
    PhysicalObservation,
)
from src.ema_filter import EMAFilter
from src.feedback import ambiguous_attempt, closed_episodes, event_start
from src.latch_storage import read_latch, save_latch
from src.monitor_config import Config, ConfigError, configure_logging
from src.nut_client import NUTClient
from src.self_test_dispatch import SelfTestDispatch, record_due_self_test
from src.virtual_ups_exporter import (
    PollPublicationContext,
    SafetyPublicationError,
    VirtualUpsExporter,
)

try:
    from systemd.daemon import notify as sd_notify  # pyright: ignore[reportMissingImports]
except ImportError:

    def sd_notify(_status: str) -> None:
        return None


logger = logging.getLogger("ups-battery-monitor")

QUICK_SELF_TEST_ADDRESS = "cyberpower@localhost"
QUICK_SELF_TEST_COMMAND = "test.battery.start.quick"
NUT_COMMAND_CONFIG_PATH = Path("/etc/nut/upsmon.conf")
RAW_LOW_CONFIRMATION_SECONDS = 2.0
# The 12-second bound covers the 10-second NUT command timeout plus a 2-second
# polling margin, while keeping an unobserved command from tainting a later
# natural blackout.
QUICK_SELF_TEST_ATTRIBUTION_WINDOW_S = 12.0


class InvalidObservationBoundary(RuntimeErrorBoundary):
    """A physical outage was observed but cannot enter the safety calculation."""

    def __init__(
        self,
        error: RuntimeErrorBoundary,
        *,
        observation: PhysicalObservation,
        snapshot: FrozenModelSnapshot,
        physical_kind: BlackoutKind,
    ) -> None:
        super().__init__(str(error))
        self.observation = observation
        self.snapshot = snapshot
        self.physical_kind = physical_kind


class PollPublisher(Protocol):
    def stage(self, context: PollPublicationContext) -> None: ...

    def publish(self, publication: SafetyPublication) -> None: ...

    def record_channel_error(self, channel: str, error: BaseException | str) -> None: ...

    def clear_channel_error(self, channel: str) -> None: ...

    def invalidate_output(self) -> None: ...

    def handle_poll_failure(
        self,
        error: BaseException,
        *,
        now: float | None = None,
        invalidate_reserve: bool = False,
    ) -> object: ...

    @property
    def watchdog_healthy(self) -> bool: ...


class RuntimeModelPort(ModelSnapshotPort, CloseablePort, Protocol):
    """Safety snapshot owner with an explicit runtime lifecycle."""

    def apply_feedback(
        self,
        *,
        ir_k: float | None = None,
        event_receipt: Mapping[str, object] | None = None,
    ) -> dict[str, tuple[float, float]]: ...

    def last_feedback(self) -> dict[str, object] | None: ...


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
    model: RuntimeModelPort
    publisher: PollPublisher
    telemetry_writer: TelemetryJsonlWriter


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
        latch_path: Path | None = None,
    ) -> None:
        self.config = config
        self._telemetry = dependencies.telemetry
        self._model = dependencies.model
        self._publisher = dependencies.publisher
        self._telemetry_writer = dependencies.telemetry_writer
        self._ema = ema_filter or EMAFilter(
            window_sec=config.ema_window_sec,
            poll_interval_sec=config.polling_interval,
        )
        self._monotonic_clock = clocks.monotonic
        self._sleeper = clocks.sleep
        self._notifier = clocks.notify
        self._latch_path = latch_path
        self._latch = self._read_latch()
        self._saved_latch = self._latch
        self._raw_low_since: float | None = None
        self._running = False
        self._started = False
        self._closed = False
        self._fatal_error: SafetyPublicationError | None = None
        self._poll_unavailable: bool | None = None
        self._last_self_test_check_date: date | None = None
        self._first_valid_observation_monotonic_ns: int | None = None
        self._feedback_replayed = False
        self._feedback_retry_after = 0.0
        self._pending_self_test_until: float | None = None
        self._self_test_dispatch = SelfTestDispatch(self._monotonic_clock)
        self._episode_kind: BlackoutKind | None = None
        self._background: BackgroundStorage | None = None
        self._poll_generation = 0

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._running = True
        self._background = BackgroundStorage(self._model.close)
        self._background.start()

    def poll_once(self) -> PollResult:
        """Read, calculate, publish safety, then append raw telemetry."""
        started = self._monotonic_clock()
        self._poll_generation += 1
        observation = self._telemetry.read()
        snapshot = self._model.current_snapshot()
        self._collect_self_test_result()
        physical_kind = self._classify_physical_observation(observation)
        if physical_kind != BlackoutKind.ONLINE:
            self._first_valid_observation_monotonic_ns = None
        try:
            _validate_observation(observation)
        except RuntimeErrorBoundary as error:
            raise InvalidObservationBoundary(
                error,
                observation=observation,
                snapshot=snapshot,
                physical_kind=physical_kind,
            ) from error
        if (
            physical_kind == BlackoutKind.ONLINE
            and self._first_valid_observation_monotonic_ns is None
        ):
            self._first_valid_observation_monotonic_ns = observation.monotonic_ns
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
        if raw.next_latch.virtual_lb and not self._latch.virtual_lb:
            now = self._monotonic_clock()
            if self._raw_low_since is None:
                self._raw_low_since = now
            elif now - self._raw_low_since >= RAW_LOW_CONFIRMATION_SECONDS:
                if not calculation.next_latch.virtual_lb:
                    logger.warning("Sustained raw reserve crossed the safety threshold")
                    calculation = raw
        else:
            self._raw_low_since = None
        publication = make_safety_publication(observation, calculation)
        context = PollPublicationContext(
            observation=observation,
            snapshot=snapshot,
            calculation=calculation,
            poll_latency_ms=max(0.0, (self._monotonic_clock() - started) * 1000.0),
            shutdown_threshold_minutes=self.config.shutdown_minutes,
        )
        self._publisher.stage(context)
        self._publisher.publish(publication)
        self._publisher.clear_channel_error("poll")
        if self._poll_unavailable is not False:
            logger.info("Safety poll recovered" if self._poll_unavailable else "Safety poll ready")
            self._poll_unavailable = False

        self._latch = calculation.next_latch
        self._saved_latch = save_latch(self._latch_path, self._latch, self._saved_latch)
        self._retain_observation(observation, physical_kind)
        return PollResult(observation, snapshot, calculation, publication)

    def _retain_observation(
        self, observation: PhysicalObservation, physical_kind: BlackoutKind, *, valid: bool = True
    ) -> None:
        background = self._background
        generation = self._poll_generation
        if background is None:
            self._process_observation(observation, physical_kind, generation, valid)
        elif not background.submit(
            lambda: self._process_observation(observation, physical_kind, generation, valid)
        ):
            self._publisher.record_channel_error(
                "storage", f"queue full; skipped {background.skipped} samples"
            )
        elif not background.learning_allowed:
            self._publisher.record_channel_error(
                "storage", "storage worker failed; learning disabled"
            )

    def _process_observation(
        self,
        observation: PhysicalObservation,
        physical_kind: BlackoutKind,
        generation: int,
        valid: bool,
    ) -> None:
        completed = self._write_telemetry(observation, physical_kind)
        if self._background is None or self._background.learning_allowed:
            self._run_model_feedback(completed)
        if (
            valid
            and generation == self._poll_generation
            and (self._background is None or self._background.learning_allowed)
        ):
            self._maybe_run_quick_self_test(observation, physical_kind, generation)

    def _read_latch(self) -> SafetyLatch:
        return read_latch(self._latch_path)

    def _maybe_run_quick_self_test(
        self, observation: PhysicalObservation, physical_kind: BlackoutKind, generation: int
    ) -> None:
        """Try the quick test at most once per UTC day, without touching safety."""
        now = _utc(observation.wall_time_utc)
        if physical_kind != BlackoutKind.ONLINE:
            return
        check_date = now.date()
        if (
            not self._self_test_horizon_elapsed(observation)
            or self._self_test_dispatch.in_flight
            or observation.battery_pct != 100.0
            or self._last_self_test_check_date == check_date
        ):
            return
        try:
            due = record_due_self_test(
                self.config,
                self._telemetry_writer,
                now,
                lambda: self._self_test_allowed(generation),
            )
            if not self._self_test_allowed(generation):
                return
            self._last_self_test_check_date = check_date
            if not due:
                return
        except (OSError, RuntimeError, ValueError):
            logger.warning("Quick UPS self-test skipped: history or telemetry is unavailable")
            return
        if not self._self_test_allowed(generation):
            return
        self._self_test_dispatch.start(
            lambda: _run_quick_self_test(lambda: self._self_test_allowed(generation)),
        )
        if not self._started:
            self._collect_self_test_result()

    def _collect_self_test_result(self) -> None:
        completed = self._self_test_dispatch.collect()
        if completed is not None:
            self._pending_self_test_until = completed + QUICK_SELF_TEST_ATTRIBUTION_WINDOW_S

    def _self_test_allowed(self, generation: int) -> bool:
        return not self._started or (
            self._running
            and generation == self._poll_generation
            and self._background is not None
            and self._background.learning_allowed
        )

    def _self_test_horizon_elapsed(self, observation: PhysicalObservation) -> bool:
        first = self._first_valid_observation_monotonic_ns
        if first is None:
            return False
        horizon_ns = self.config.ema_window_sec * 1_000_000_000
        return observation.monotonic_ns - first >= horizon_ns

    def _classify_physical_observation(self, observation: PhysicalObservation) -> BlackoutKind:
        """Classify a poll and retain one causal kind for its battery episode."""
        flags = frozenset(observation.raw_status.split())
        if {"OB", "CAL"}.intersection(flags):
            self._self_test_dispatch.attribution_allowed = False
            if "OB" in flags and (
                observation.input_voltage_v is None or observation.input_voltage_v <= 0
            ):
                self._pending_self_test_until = None
                self._episode_kind = BlackoutKind.BLACKOUT_REAL
            if self._episode_kind is None:
                now = self._monotonic_clock()
                if (
                    "CAL" in flags
                    and self._pending_self_test_until is not None
                    and now <= self._pending_self_test_until
                ):
                    self._episode_kind = BlackoutKind.BLACKOUT_TEST
                    self._pending_self_test_until = None
                else:
                    self._pending_self_test_until = None
                    self._episode_kind = BlackoutKind.BLACKOUT_REAL
            return classify_physical_observation(observation, attributed_kind=self._episode_kind)
        if "OL" in flags:
            self._episode_kind = None
        if self._pending_self_test_until is not None and self._monotonic_clock() > (
            self._pending_self_test_until
        ):
            self._pending_self_test_until = None
        return classify_physical_observation(observation)

    def _write_telemetry(
        self, observation: PhysicalObservation, physical_kind: BlackoutKind
    ) -> tuple[dict[str, object], ...] | None:
        try:
            self._telemetry_writer.write(observation, physical_kind)
        except (OSError, StoragePortError) as error:
            logger.warning("Telemetry sample unavailable: %s", error)
            self._publisher.record_channel_error("storage", error)
            return None
        else:
            if self._background is None or self._background.learning_allowed:
                self._publisher.clear_channel_error("storage")
            return self._telemetry_writer.take_completed_episode()

    def _run_model_feedback(self, completed: tuple[dict[str, object], ...] | None) -> None:
        """Replay durable episodes and retry failures after a short delay."""
        if time.monotonic() < self._feedback_retry_after:
            return
        try:
            if not self._feedback_replayed:
                self._recover_model_update()
                records = self._telemetry_writer.read_feedback_records()
                self._apply_feedback(closed_episodes(records), records)
                self._feedback_replayed = True
            elif completed is not None:
                self._apply_feedback((completed,))
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError) as error:
            self._feedback_replayed = False
            self._feedback_retry_after = time.monotonic() + 30.0
            logger.warning("Model feedback unavailable: %s", error)

    def _apply_feedback(
        self,
        episodes: tuple[tuple[dict[str, object], ...], ...],
        records: Sequence[Mapping[str, object]] | None = None,
    ) -> None:
        if not episodes:
            return
        event_kinds = self._telemetry_writer.event_kinds()
        attempts = self._telemetry_writer.self_test_attempts()
        path = self.config.model_dir / "telemetry.jsonl"
        records = records or (read_telemetry(path).records if attempts and path.exists() else ())
        for episode in episodes:
            raw_event_at = event_start(episode)
            if raw_event_at is None:
                continue
            event_at = utc_second(raw_event_at)
            if ambiguous_attempt(event_at, attempts, records, QUICK_SELF_TEST_ATTRIBUTION_WINDOW_S):
                logger.info("IR feedback skipped: event may follow a self-test attempt")
                continue
            kind = event_kinds.get(event_at)
            if kind in {"self_test", "model_update"}:
                continue
            if kind != "ir_observation":
                observation = extract_ir_observation(episode, event_at=event_at)
                if observation is None:
                    continue
                self._telemetry_writer.record_ir_observation(observation)
                event_kinds[event_at] = "ir_observation"
            observations = [
                item
                for item in self._telemetry_writer.ir_observations()
                if item["event_at"] <= event_at
            ]
            snapshot = self._model.current_snapshot()
            proposal = propose_ir_cohort_feedback(observations, None, snapshot)
            if proposal is None:
                continue
            field = "physics.ir_compensation.k_volts_per_percent"
            changes = self._model.apply_feedback(
                ir_k=proposal.to_value,
                event_receipt={
                    "event_at": event_at,
                    "evidence_at": proposal.evidence_at,
                    "reason": proposal.reason,
                    "field_metadata": {
                        field: {
                            "evidence_at": proposal.evidence_at,
                            "reason": proposal.reason,
                        }
                    },
                },
            )
            if not changes:
                continue
            self._recover_model_update()
            event_kinds[event_at] = "model_update"

    def _recover_model_update(self) -> None:
        last_feedback = getattr(self._model, "last_feedback", None)
        if last_feedback is None:
            return
        receipt = last_feedback()
        if receipt is not None:
            self._telemetry_writer.upsert_model_update(receipt)

    def run(self) -> None:
        """Poll once per monotonic second; secondary failures never create a second path."""
        self.start()
        next_deadline = self._monotonic_clock()
        ready_sent = False
        try:
            while self._running:
                keep_running, published = self._run_poll_iteration()
                if not keep_running:
                    break
                ready_sent = self._notify_iteration(published, ready_sent)
                next_deadline = self._wait_for_next_poll(next_deadline)
        finally:
            self.shutdown()
        if self._fatal_error is not None:
            raise self._fatal_error

    def _notify_iteration(self, published: bool, ready_sent: bool) -> bool:
        if published and not ready_sent:
            self._notifier("READY=1")
            ready_sent = True
        if self._running and self._publisher.watchdog_healthy:
            self._notifier("WATCHDOG=1")
        return ready_sent

    def _wait_for_next_poll(self, next_deadline: float) -> float:
        next_deadline += float(self.config.polling_interval)
        now = self._monotonic_clock()
        if next_deadline <= now:
            return now
        self._sleeper(next_deadline - now)
        return next_deadline

    def _run_poll_iteration(self) -> tuple[bool, bool]:
        try:
            self.poll_once()
        except InvalidObservationBoundary as exc:
            return self._handle_invalid_observation(exc)
        except SafetyPublicationError as exc:
            self._handle_publication_failure(exc)
            return False, False
        except (
            OSError,
            ConnectionError,
            TimeoutError,
            ValueError,
            RuntimeErrorBoundary,
        ) as exc:
            return self._handle_poll_failure(exc)
        return True, True

    def _handle_poll_failure(self, error: BaseException) -> tuple[bool, bool]:
        self._poll_unavailable = True
        self._raw_low_since = None
        self._first_valid_observation_monotonic_ns = None
        self._publisher.record_channel_error("poll", error)
        logger.warning(
            "Safety poll unavailable: %s",
            error,
            extra={"event_type": "poll_unavailable"},
        )
        try:
            self._publisher.handle_poll_failure(
                error,
                now=self._monotonic_clock(),
                invalidate_reserve=isinstance(error, InvalidObservationBoundary),
            )
        except SafetyPublicationError as publication_error:
            self._handle_publication_failure(publication_error, fail_safe=True)
            return False, False
        return True, False

    def _handle_invalid_observation(
        self,
        error: InvalidObservationBoundary,
    ) -> tuple[bool, bool]:
        """Run fail-safe freshness handling before retaining a physical outage."""
        continued, _ = self._handle_poll_failure(error)
        observation = error.observation
        voltage = observation.battery_voltage_v
        load = observation.load_percent
        observation = replace(
            observation,
            battery_voltage_v=voltage
            if voltage is not None and math.isfinite(voltage) and voltage > 0
            else None,
            load_percent=load
            if load is not None and math.isfinite(load) and 0 <= load <= 100
            else None,
        )
        self._retain_observation(observation, error.physical_kind, valid=False)
        return continued, False

    def _handle_publication_failure(
        self,
        error: SafetyPublicationError,
        *,
        fail_safe: bool = False,
    ) -> None:
        self._publisher.record_channel_error("poll", error)
        self._fatal_error = error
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
        self._running = False

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._running = False
        shutdown_error = self._shutdown_components()
        # A fatal safety publication error is the actionable root cause.  Do
        # not replace it with a best-effort cleanup error from this method.
        if self._fatal_error is None and shutdown_error is not None:
            raise shutdown_error

    def _shutdown_components(self) -> BaseException | None:
        """Attempt every cleanup step and return the first cleanup failure."""
        first_error: BaseException | None = None
        steps = (
            ("Model owner", self._close_model_owner),
            ("Shutdown notification", lambda: self._notifier("STOPPING=1")),
        )
        for label, action in steps:
            first_error = attempt_shutdown_step(label, action, first_error)
        return first_error

    def _close_model_owner(self) -> None:
        if self._background is None:
            self._model.close()
        else:
            self._background.stop()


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
        telemetry_writer = TelemetryJsonlWriter(
            config.model_dir,
            silent_window_sec=config.ema_window_sec,
        )
        exporter = VirtualUpsExporter(
            virtual_ups_path=virtual_ups_path,
            max_publication_age_s=publication_age_s,
            recharge_start=telemetry_writer.recharge_start(),
        )
        client = NUTClient(
            host=config.nut_host,
            port=config.nut_port,
            timeout=config.nut_timeout,
            ups_name=config.ups_name,
        )
        return MonitorDaemon(
            config,
            RuntimeDependencies(
                telemetry=NutTelemetry(client),
                model=model,
                publisher=exporter,
                telemetry_writer=telemetry_writer,
            ),
            latch_path=virtual_ups_path.with_name(virtual_ups_path.name + ".latch"),
        )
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
        daemon.request_stop()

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


def _run_quick_self_test(allowed: Callable[[], bool] = lambda: True) -> None:
    username, password = _read_nut_command_credentials()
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
                QUICK_SELF_TEST_ADDRESS,
                QUICK_SELF_TEST_COMMAND,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError("NUT command could not be started") from error
    if result.returncode != 0:
        raise RuntimeError("NUT command returned an error")
    logger.info("Quick UPS self-test started")


def _read_nut_command_credentials() -> tuple[str, str]:
    try:
        lines = NUT_COMMAND_CONFIG_PATH.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise RuntimeError("NUT command credentials are unavailable") from error
    for line in lines:
        try:
            fields = shlex.split(line, comments=True)
        except ValueError as error:
            raise RuntimeError("NUT command configuration is malformed") from error
        if not fields or fields[0] != "MONITOR":
            continue
        if len(fields) < 5 or not fields[3] or not fields[4]:
            raise RuntimeError("NUT command credentials are malformed")
        return fields[3], fields[4]
    raise RuntimeError("NUT command credentials are unavailable")


if __name__ == "__main__":
    main()
