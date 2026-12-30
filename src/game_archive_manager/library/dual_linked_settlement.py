"""Explicit settlement of verified completed linked synthetic attempts.

Review is read-only. Both cooperating engine exclusions are required to
validate linked source/output evidence and to settle exactly one stopped
attempt. Independent stopped-write attestation is mandatory; neither a
completed worker nor an acquired lock establishes external quiescence.
Release and acknowledgement are distinct durable writes. Any partial commit
is retained and requires a fresh explicit review. No started recovery,
automatic settlement, retry, cleanup, actual archives or production use.
"""
from dataclasses import dataclass
from threading import RLock

from .cooperative_worker_gate import AttemptOwnership
from .dual_engine_batch import _plan, _snapshot
from .dual_engine_settlement import SettlementItem, SettlementResult
from .dual_linked_queue_handoff import LinkedQueueReview, ReviewedLinkedQueueHandoff
from .persistent_job_journal import _claim_events
from .persistent_storage_reservations import _reason


@dataclass(frozen=True)
class LinkedSettlementPreview:
    review: LinkedQueueReview
    item: SettlementItem
    job_history: tuple
    reservation_history: tuple


class ReviewedLinkedSettlement:
    """Exact reviewed settlement of one completed linked pipeline stage."""

    def __init__(self, finalizer, extraction_job_id, *, development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit development-only linked settlement required.")
        self._handoff = ReviewedLinkedQueueHandoff(
            finalizer, extraction_job_id, development_mode=True)
        self._gate = finalizer._gate
        self._issued = None
        self._lock = RLock()

    def _collect(self, held):
        review, (history, ledger), _ = self._handoff._review_held(held)
        if review.stage == "download_settlement_required":
            kind, job_id = "download", review.download_job_id
        elif review.stage == "extraction_settlement_required":
            kind, job_id = "extract", review.extraction_job_id
        else:
            raise ValueError("Exact verified completed linked settlement stage required.")
        if review.source is None or review.plan.blockers != (f"unresolved_attempt:{job_id}",):
            raise ValueError("Unrelated unresolved or mismatched evidence; reconcile separately.")
        row = next(r for r in review.plan.rows if r.job.demand.job_id == job_id)
        job = row.job
        if job.kind != kind or job.state != "stopped" or job.outcome != "completed":
            raise ValueError("Exact completed stopped attempt required.")
        owner = AttemptOwnership(job_id, job.reservation_id, job.attempt_id)
        if kind == "download" and owner != review.source.ownership:
            raise ValueError("Exact verified download ownership required.")
        events = tuple(e for e in history if e.record.attempt_id == owner.attempt_id)
        starts = tuple(e for e in events if e.action == "start")
        stops = tuple(e for e in events if e.action == "stop")
        if (len(starts) != 1 or len(stops) != 1 or stops[0].record != job
                or stops[0].revision <= starts[0].revision):
            raise ValueError("Exact historical stopped attempt required.")
        claims = _claim_events(ledger, job.demand, owner.reservation_id)
        if (claims[0].action != "admit" or claims[0].revision != job.admission_revision
                or (row.claim is not None and
                    (len(claims) != 1 or row.claim != claims[0].reservation))
                or (row.claim is None and
                    (len(claims) != 2 or claims[1].action != "release"
                     or claims[1].revision <= stops[0].ledger_revision))):
            raise ValueError("Exact stopped claim or committed release required.")
        if _snapshot(self._gate, review.plan) != (history, ledger):
            raise ValueError("Linked settlement evidence changed; review again.")
        return LinkedSettlementPreview(review, SettlementItem(kind, owner,
            job.outcome, stops[0].revision, row.claim is not None), history, ledger)

    def preview(self):
        """Read-only review, including independent validation of retained files."""
        with self._lock:
            self._issued = None
            with self._handoff._finalizer._held() as held:
                preview = self._collect(held)
            self._issued = preview
            return preview

    def confirm(self, preview, *, reason, writes_stopped=False, confirmed=False):
        if writes_stopped is not True or confirmed is not True:
            raise PermissionError("Independent stopped-write attestation and confirmation required.")
        reason = _reason(reason)
        with self._lock:
            if type(preview) is not LinkedSettlementPreview or preview is not self._issued:
                raise ValueError("Exact current issued linked settlement preview required.")
            self._issued = None
            gate = self._gate
            item = preview.item
            history, ledger = preview.job_history, preview.reservation_history
            releases = []

            def current():
                plan = _plan(gate)
                if _snapshot(gate, plan) != (history, ledger):
                    raise ValueError("Linked settlement evidence changed; review again.")
                return plan

            with self._handoff._finalizer._held() as held:
                if self._collect(held) != preview:
                    raise ValueError("Linked settlement evidence changed; review again.")
                lease = held[0] if item.kind == "download" else held[1]
                owner = item.ownership
                # Only a verified stopped record is adopted; do not recover a
                # started attempt or hold admission over file inspection.
                with gate._worker_admission(lease) as admission, gate._guard:
                    plan = current()
                    row = admission._row(plan, owner.job_id)
                    if row.job.state != "stopped" or row.job.outcome != "completed":
                        raise ValueError("Exact completed stopped attempt required.")
                    token = admission.recover_reviewed(plan, owner.job_id,
                        owner.attempt_id, owner.reservation_id, reason=reason,
                        writes_stopped=True, confirmed=True)
                    current()
                    if item.release_pending:
                        released = admission.release_stopped(token, reason=reason,
                            writes_stopped=True, confirmed=True)
                        releases.append(released)
                        ledger = (*ledger, released.saved)
                        current()
                # Release is durable; any change or failure now leaves an
                # explicit stopped/released gap. Never synthesize a rollback.
                fresh = self._collect(held)
                if (fresh.item.ownership != owner or fresh.item.kind != item.kind
                        or fresh.item.stop_revision != item.stop_revision
                        or fresh.item.release_pending
                        or fresh.review.source != preview.review.source
                        or fresh.review.stage != preview.review.stage
                        or (fresh.job_history, fresh.reservation_history) != (history, ledger)):
                    raise ValueError("Linked release evidence changed; reconcile separately.")
                with gate._worker_admission(lease) as admission, gate._guard:
                    current()
                    acknowledged = admission.acknowledge_release(token,
                        reason=reason, confirmed=True)
                    history = (*history, acknowledged.saved)
                    current()
                return SettlementResult((item,), tuple(releases), (acknowledged,))
