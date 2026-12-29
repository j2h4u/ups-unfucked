"""Keep episode tracking responsive while ordered storage runs separately."""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum, auto

from src.adapters.telemetry_evidence import evidence_from_row
from src.adapters.telemetry_jsonl import TelemetryJsonlWriter
from src.application.episode_tracker import EpisodeTracker, EpisodeUpdate
from src.application.errors import UncertainAppendError
from src.domain.values import BlackoutKind, PhysicalObservation
from src.runtime_feedback import RuntimeFeedback

logger = logging.getLogger("ups-battery-monitor")
_RETRY_SECONDS = 30.0
_DRAIN_SECONDS = 5.0


class _Phase(Enum):
    RESTORING = auto()
    REPLAYING = auto()
    STEADY = auto()
    STOPPED = auto()


@dataclass(frozen=True, slots=True)
class _Sample:
    observation: PhysicalObservation
    kind: BlackoutKind
    generation: int
    valid: bool
    update: EpisodeUpdate


class RuntimeRepository:
    """Own live episode state and serialize all durable evidence operations."""

    def __init__(self, config, model, *, on_error, clear_error, restore_recharge) -> None:
        self._config = config
        self._model = model
        self._on_error = on_error
        self._clear_error = clear_error
        self._restore_recharge = restore_recharge
        self._callback = None
        self._deferred: _Sample | None = None
        self._tracker = EpisodeTracker(silent_window_sec=config.ema_window_sec)
        self._lock = threading.Lock()
        self._queue: queue.Queue[_Sample] = queue.Queue(maxsize=3600)
        self._stop = threading.Event()
        self._deadline: float | None = None
        self._phase = _Phase.RESTORING
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._started = False
        self._ready = False
        self._gap = False
        self._latest_activity: datetime | None = None
        self._summaries: deque[EpisodeUpdate] = deque()
        self._history_ready = False
        self._history_retry = 0.0
        self.skipped = 0

    def set_self_test_callback(self, callback: Callable) -> None:
        self._callback = callback

    @property
    def learning_allowed(self) -> bool:
        with self._lock:
            return self._ready and self._learning_eligible()

    def _learning_eligible(self) -> bool:
        return self._phase is _Phase.STEADY and self._history_ready and not self._gap

    def start(self) -> None:
        try:
            self._thread.start()
        except RuntimeError as error:
            self._fail(f"cannot start storage worker: {error}", permanent=True)
        else:
            self._started = True

    def observe(
        self, observation: PhysicalObservation, kind: BlackoutKind, generation: int, valid: bool
    ) -> None:
        with self._lock:
            if not self._started or self._phase is _Phase.STOPPED or self._queue.full():
                self.skipped += 1
                self._gap = True
                first_skip = self.skipped == 1
                reason = (
                    "storage worker stopped"
                    if self._phase is _Phase.STOPPED
                    else "storage queue full"
                )
            else:
                update = self._tracker.observe(observation, kind)
                if {"OB", "CAL"} & set(observation.raw_status.split()):
                    self._remember_activity(observation.wall_time_utc)
                self._queue.put_nowait(_Sample(observation, kind, generation, valid, update))
                first_skip = False
        if first_skip:
            self._on_error(f"{reason}; samples skipped; learning disabled")

    def stop(self) -> None:
        self._deadline = time.monotonic() + _DRAIN_SECONDS
        self._stop.set()
        if not self._started:
            self._model.close()
            return
        self._thread.join(timeout=_DRAIN_SECONDS)
        if self._thread.is_alive():
            logger.error("Storage worker still draining; model ownership retained")

    def _remember_activity(self, at: datetime) -> None:
        at = (at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)).astimezone(
            timezone.utc
        )
        if self._latest_activity is None or at > self._latest_activity:
            self._latest_activity = at

    def _fail(self, message: str, *, permanent: bool = False) -> None:
        with self._lock:
            self._ready = False
            self._gap |= permanent
        self._on_error(message)
        logger.error("%s", message)

    def _run(self) -> None:
        try:
            self._run_storage()
        finally:
            with self._lock:
                self._phase = _Phase.STOPPED
            self._model.close()

    def _run_storage(self) -> None:
        restored = self._restore()
        if restored is None:
            return
        writer, records, tracker = restored
        self._phase = _Phase.REPLAYING
        feedback = None
        retry_after = 0.0
        while True:
            self._recover_history(writer)
            if self._should_initialize(feedback, retry_after):
                try:
                    feedback = self._initialize_feedback(writer, records)
                except Exception as error:
                    feedback = None
                    records = None
                    retry_after = time.monotonic() + _RETRY_SECONDS
                    self._fail(f"model feedback unavailable: {error}")
            self._update_ready(tracker, feedback)
            if self._stop.is_set() and self._queue.empty():
                if self._stop_caught_up(feedback):
                    break
                self._history_retry = 0.0
                retry_after = 0.0
                continue
            try:
                item = self._queue.get(timeout=0.1)
            except queue.Empty:
                feedback, records, retry_after = self._retry_callback(
                    feedback, records, retry_after
                )
                continue
            update = (
                tracker.observe(item.observation, item.kind)
                if self._phase is _Phase.REPLAYING
                else item.update
            )
            try:
                if not self._persist(writer, update):
                    break
                feedback, failed = self._after_persist(writer, feedback, item, update)
                records, retry_after = self._next_retry(feedback, records, retry_after, failed)
            finally:
                self._queue.task_done()
        self._flush_summaries(writer)
        if feedback is None or self._gap:
            self._on_error("shutdown left feedback assessment incomplete or ambiguous")

    def _stop_caught_up(self, feedback) -> bool:
        return (
            self._history_ready and (feedback is not None or self._gap)
        ) or not self._wait_retry()

    def _next_retry(self, feedback, records, retry_after, failed):
        if failed:
            retry_after = time.monotonic() + _RETRY_SECONDS
        return (records if feedback is not None else None), retry_after

    def _after_persist(self, writer, feedback, item, update):
        feedback = self._finish_summary(writer, feedback, update)
        if feedback is None:
            return None, False
        try:
            self._process_feedback(feedback, item, update)
        except Exception as error:
            self._fail(f"model feedback unavailable: {error}")
            return None, True
        if not self._gap:
            self._clear_error()
        return feedback, False

    def _flush_summaries(self, writer) -> None:
        if not self._summaries:
            return
        self._history_retry = 0.0
        self._recover_history(writer)
        if self._summaries:
            logger.error("Shutdown left %d episode summaries unpersisted", len(self._summaries))

    def _initialize_feedback(self, writer, records):
        if records is None:
            records = writer.read_feedback_records()
        feedback = RuntimeFeedback(writer, self._model, records, allowed=self._learning_eligible)
        feedback.replay()
        activity = feedback.latest_activity()
        if activity is not None:
            with self._lock:
                self._remember_activity(activity)
        return feedback

    def _should_initialize(self, feedback, retry_after: float) -> bool:
        return feedback is None and self._learning_eligible() and time.monotonic() >= retry_after

    def _update_ready(self, tracker, feedback) -> None:
        with self._lock:
            if self._phase is _Phase.REPLAYING and self._queue.empty():
                self._tracker = tracker
                self._phase = _Phase.STEADY
            self._ready = feedback is not None and self._learning_eligible()

    def _process_feedback(self, feedback, item: _Sample, update: EpisodeUpdate) -> None:
        feedback.remember_rows(update.rows)
        if update.completed is not None and self._learning_eligible():
            feedback.completed(update.completed, update.kind)
        self._run_callback(feedback, item)

    def _finish_summary(self, writer, feedback, update: EpisodeUpdate):
        if update.completed is None:
            return feedback
        self._queue_summary(update)
        self._recover_history(writer)
        return feedback if self._history_ready else None

    def _restore(self):
        while True:
            try:
                writer = TelemetryJsonlWriter(self._config.model_dir)
                records = writer.restore_records()
                tracker = EpisodeTracker(silent_window_sec=self._config.ema_window_sec)
                tracker.restore(tuple(evidence_from_row(row) for row in records))
                start, last = tracker.recharge_start(), tracker.recharge_last()
                if start is not None and last is not None:
                    self._restore_recharge(start, last)
                if not self._gap:
                    self._clear_error()
                return writer, records, tracker
            except Exception as error:
                self._fail(f"cannot restore storage: {error}")
                if not self._wait_retry():
                    self._on_error(
                        f"shutdown left storage restore incomplete; {self._queue.qsize()} samples pending"
                    )
                    return None

    def _persist(self, writer, update: EpisodeUpdate) -> bool:
        while True:
            try:
                writer.persist_rows(update)
                return True
            except UncertainAppendError as error:
                self._fail(
                    f"raw append outcome uncertain; assessment incomplete: {error}", permanent=True
                )
                return False
            except Exception as error:
                self._fail(f"storage worker failed: {error}")
                if not self._wait_retry():
                    self._on_error(
                        f"shutdown left raw sample unpersisted; {self._queue.qsize()} more pending"
                    )
                    return False

    def _wait_retry(self) -> bool:
        if not self._stop.is_set():
            if not self._stop.wait(_RETRY_SECONDS):
                return True
        remaining = (self._deadline or 0.0) - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(_RETRY_SECONDS, remaining, 0.1))
        return time.monotonic() < (self._deadline or 0.0)

    def _queue_summary(self, update: EpisodeUpdate) -> None:
        if len(self._summaries) == 3600:
            self._fail("summary queue full; learning disabled", permanent=True)
            return
        self._summaries.append(update)
        self._history_ready = False

    def _recover_history(self, writer) -> None:
        if self._history_ready or time.monotonic() < self._history_retry:
            return
        try:
            writer.retry_reconciliation()
            while self._summaries:
                writer.persist_summary(self._summaries[0])
                self._summaries.popleft()
        except Exception as error:
            self._history_retry = time.monotonic() + _RETRY_SECONDS
            self._fail(f"history unavailable: {error}")
        else:
            self._history_ready = True

    def _run_callback(self, feedback, item: _Sample) -> None:
        self._deferred = None
        if not self._stop.is_set() and self.learning_allowed and self._callback is not None:
            with self._lock:
                activity = self._latest_activity
            completed = self._callback(
                item.observation,
                item.kind,
                item.generation,
                item.valid,
                (activity, lambda at: self._record_attempt(feedback, at)),
            )
            if completed is False:
                self._deferred = item

    def _retry_callback(self, feedback, records, retry_after):
        if feedback is None or self._deferred is None:
            return feedback, records, retry_after
        try:
            self._run_callback(feedback, self._deferred)
        except Exception as error:
            self._fail(f"model feedback unavailable: {error}")
            return None, None, time.monotonic() + _RETRY_SECONDS
        return feedback, records, retry_after

    def _record_attempt(self, feedback, at: datetime) -> None:
        feedback.record_attempt(at)
        with self._lock:
            self._remember_activity(at)
