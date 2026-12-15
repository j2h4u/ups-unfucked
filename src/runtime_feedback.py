"""Replay durable outage evidence and commit model feedback in order."""

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import datetime

from src.application.feedback import (
    QUICK_SELF_TEST_ATTRIBUTION_WINDOW_S,
    FeedbackEvidence,
    FeedbackPlan,
    closed_episodes,
    event_start,
    plan_ir_feedback,
)
from src.domain.time import utc_second
from src.domain.values import BlackoutKind

_FIELD = "physics.ir_compensation.k_volts_per_percent"
_LOG = logging.getLogger(__name__)


class RuntimeFeedback:
    """Own the in-memory feedback indexes on the storage worker thread."""

    def __init__(
        self,
        writer,
        model,
        records: Sequence[Mapping[str, object]],
        *,
        allowed: Callable[[], bool] = lambda: True,
    ) -> None:
        self._writer = writer
        self._model = model
        self._allowed = allowed
        self._records = list(records)
        self._kinds = writer.event_kinds()
        self._attempts = list(writer.self_test_attempts())
        self._observations = writer.ir_observations()
        self._recover_receipt()

    def replay(self) -> None:
        self._recover_receipt()
        for episode in closed_episodes(self._records):
            self.completed(episode, None)

    def remember_rows(self, rows: Sequence[Mapping[str, object]]) -> None:
        self._records.extend(rows)

    def latest_activity(self) -> datetime | None:
        values = list(self._attempts)
        values.extend(
            str(row["at"])
            for row in self._records
            if "at" in row and {"OB", "CAL"}.intersection(str(row.get("status", "")).split())
        )
        return max(
            (datetime.fromisoformat(at.replace("Z", "+00:00")) for at in values), default=None
        )

    def record_attempt(self, at: datetime) -> None:
        self._writer.record_self_test_attempt(at)
        self._attempts.append(utc_second(at.isoformat()))

    def completed(self, episode: Sequence[Mapping[str, object]], kind: BlackoutKind | None) -> None:
        self._recover_receipt()
        if kind == BlackoutKind.BLACKOUT_TEST:
            at = event_start(episode)
            if at is not None:
                self._kinds[utc_second(at)] = "self_test"
            return
        if not self._eligible(episode):
            return
        plan = self._plan(episode, kind)
        if plan is None:
            return
        if plan.observation is not None:
            if not self._allowed():
                _LOG.warning(
                    "feedback assessment incomplete: storage evidence has a gap at %s",
                    plan.event_at,
                )
                return
            self._writer.record_ir_observation(plan.observation)
            self._observations.append(asdict(plan.observation))
            self._kinds[plan.event_at] = "ir_observation"
        if plan.proposal is None:
            return
        if not self._allowed():
            _LOG.warning(
                "feedback assessment incomplete: storage evidence has a gap at %s", plan.event_at
            )
            return
        proposal = plan.proposal
        changes = self._model.apply_feedback(
            ir_k=proposal.to_value,
            event_receipt={
                "event_at": plan.event_at,
                "evidence_at": proposal.evidence_at,
                "reason": proposal.reason,
                "field_metadata": {
                    _FIELD: {"evidence_at": proposal.evidence_at, "reason": proposal.reason}
                },
            },
        )
        if changes:
            self._recover_receipt()

    def _eligible(self, episode: Sequence[Mapping[str, object]]) -> bool:
        start = event_start(episode)
        if not self._allowed():
            _LOG.warning("feedback assessment incomplete: storage evidence has a gap at %s", start)
            return False
        return True

    def _plan(
        self, episode: Sequence[Mapping[str, object]], kind: BlackoutKind | None
    ) -> FeedbackPlan | None:
        evidence = FeedbackEvidence(self._kinds, self._attempts, self._records, self._observations)
        plan = plan_ir_feedback(
            episode,
            evidence,
            self._model.current_snapshot(),
            QUICK_SELF_TEST_ATTRIBUTION_WINDOW_S,
            provenance_confirmed=kind == BlackoutKind.BLACKOUT_REAL,
        )
        if plan == "ambiguous_attempt":
            _LOG.warning(
                "feedback excluded: self-test attempt provenance is unresolved at %s",
                event_start(episode),
            )
            return None
        if plan == "unresolved_provenance":
            _LOG.warning(
                "feedback excluded: outage provenance is unresolved at %s", event_start(episode)
            )
            return None
        return plan

    def _recover_receipt(self) -> None:
        last_feedback = getattr(self._model, "last_feedback", None)
        receipt = last_feedback() if last_feedback is not None else None
        if receipt is None:
            return
        event_at = utc_second(str(receipt["event_at"]))
        if self._kinds.get(event_at) == "model_update":
            return
        self._writer.upsert_model_update(receipt)
        self._kinds[event_at] = "model_update"
        if _FIELD in receipt["changes"]:
            cutoff = utc_second(str(receipt["evidence_at"]))
            self._observations = [row for row in self._observations if row["event_at"] > cutoff]
