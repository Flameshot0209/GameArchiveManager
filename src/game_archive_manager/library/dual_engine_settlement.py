"""Explicit post-join settlement for reviewed generated-file batches.

A returned batch outcome is not authority to release a reservation. Require
the exact issued settlement preview, independently attested stopped writes,
explicit confirmation, both selected engine exclusions, and unchanged durable
job and reservation evidence. Never convert a started or unknown attempt to
completion here. Release and acknowledgement are separate durable commits;
a failed acknowledgement leaves a reviewable released/stopped gap, not a
fabricated rollback. No automatic settlement, retry, repair or production use.
"""
from contextlib import ExitStack
from dataclasses import dataclass
from threading import RLock

from .cooperative_worker_gate import AttemptOwnership
from .dual_engine_batch import BatchAttempt, ReviewedBatchResult, _plan
from .dual_engine_lifetime_gate import DualEngineLifetimeGate
from .persistent_job_journal import _claim_events
from .persistent_storage_reservations import _reason
from .synthetic_transfer import TransferResult
from .synthetic_extraction import ExtractionResult


@dataclass(frozen=True)
class SettlementItem:
    kind: str
    ownership: AttemptOwnership
    outcome: str
    stop_revision: int
    release_pending: bool


@dataclass(frozen=True)
class SettlementPreview:
    items: tuple[SettlementItem, ...]
    job_history: tuple
    reservation_history: tuple


@dataclass(frozen=True)
class SettlementResult:
    items: tuple[SettlementItem, ...]
    releases: tuple
    acknowledgements: tuple


class ReviewedBatchSettlement:
    """One review/confirm operation over selected, durably stopped attempts."""

    def __init__(self, gate, *, development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit development-only settlement required.")
        if type(gate) is not DualEngineLifetimeGate:
            raise ValueError("Exact dual engine gate required.")
        gate._check()
        self._gate = gate
        self._issued = None
        self._lock = RLock()

    def _evidence(self):
        gate = self._gate
        with gate._guard, gate._journal._lock:
            gate._check()
            history, ledger = gate._journal._evidence()
            current = _plan(gate)
            if (gate._journal._evidence() != (history, ledger)
                    or current.journal_revision != len(history)
                    or current.reservation_revision != len(ledger)):
                raise ValueError("Settlement evidence changed; review again.")
            return current, history, ledger

    def _collect(self, batch, selected):
        current, history, ledger = self._evidence()
        if (type(batch) is not ReviewedBatchResult
                or batch.reviewed.journal_id != current.journal_id
                or batch.reviewed.reservation_store_id != current.reservation_store_id
                or batch.reviewed.blockers):
            raise ValueError("Exact bound reviewed batch required.")
        proposed = batch.reviewed.proposed
        if (type(batch.attempts) is not tuple or not 1 <= len(proposed) <= 2
                or len(batch.attempts) != len(proposed)
                or len({r.job.kind for r in proposed}) != len(proposed)):
            raise ValueError("Exact ordered batch outcomes required.")
        if (type(selected) is not tuple or not 1 <= len(selected) <= 2
                or any(type(j) is not str for j in selected)
                or len(set(selected)) != len(selected)):
            raise ValueError("Explicit distinct selected job identities required.")
        if any(not b.startswith("unresolved_attempt:") for b in current.blockers):
            raise ValueError("Mismatched reservation evidence; reconcile separately.")
        items = []
        for before, attempt in zip(proposed, batch.attempts, strict=True):
            job_id = before.job.demand.job_id
            kind = before.job.kind
            if (type(attempt) is not BatchAttempt or attempt.job_id != job_id
                    or attempt.kind != kind):
                raise ValueError("Exact ordered batch outcomes required.")
            if job_id not in selected:
                continue
            expected = TransferResult if kind == "download" else ExtractionResult
            result = attempt.result
            if type(result) is not expected or attempt.error is not None:
                raise ValueError("Selected job has no returned stopped outcome; reconcile separately.")
            owner = result.ownership
            if (type(owner) is not AttemptOwnership or owner.job_id != job_id
                    or owner.reservation_id != before.job.reservation_id):
                raise ValueError("Exact batch attempt ownership required.")
            row = next((r for r in current.rows if r.job.demand.job_id == job_id), None)
            if (row is None or row.job.kind != kind or row.job.state != "stopped"
                    or row.job.demand != before.job.demand
                    or row.job.reservation_id != owner.reservation_id
                    or row.job.attempt_id != owner.attempt_id
                    or row.job.outcome != result.outcome):
                raise ValueError("Exact current durable stopped outcome required.")
            unresolved = tuple(r for r in current.rows if r.job.kind == kind
                               and r.job.state in ("started", "stopped"))
            if unresolved != (row,):
                raise ValueError("Ambiguous same-engine attempt; reconcile separately.")
            events = tuple(e for e in history if e.record.attempt_id == owner.attempt_id)
            starts = tuple(e for e in events if e.action == "start")
            stops = tuple(e for e in events if e.action == "stop")
            if (len(starts) != 1 or len(stops) != 1 or stops[0].record != row.job
                    or starts[0].revision <= batch.reviewed.journal_revision
                    or stops[0].revision <= starts[0].revision):
                raise ValueError("Exact historical start and stop required.")
            claims = _claim_events(ledger, row.job.demand, owner.reservation_id)
            if (claims[0].action != "admit"
                    or claims[0].revision != row.job.admission_revision
                    or (row.claim is not None and
                        (len(claims) != 1 or row.claim != claims[0].reservation))
                    or (row.claim is None and
                        (len(claims) != 2 or claims[-1].action != "release"
                         or claims[-1].revision <= stops[0].ledger_revision))):
                raise ValueError("Exact stopped claim or committed release required.")
            items.append(SettlementItem(kind, owner, row.job.outcome,
                                        stops[0].revision, row.claim is not None))
        if {i.ownership.job_id for i in items} != set(selected):
            raise ValueError("Selected job is not in the reviewed batch.")
        return SettlementPreview(tuple(items), history, ledger)

    def preview(self, batch, selected):
        """Read-only review; no inference of stopped writes from a batch result."""
        with self._lock:
            self._issued = None
            preview = self._collect(batch, selected)
            self._issued = (preview, batch, selected)
            return preview

    def confirm(self, preview, *, reason, writes_stopped=False, confirmed=False):
        if writes_stopped is not True or confirmed is not True:
            raise PermissionError("Independent stopped-write attestation and confirmation required.")
        reason = _reason(reason)
        with self._lock:
            if (type(preview) is not SettlementPreview or self._issued is None
                    or preview is not self._issued[0]):
                raise ValueError("Exact current issued settlement preview required.")
            _, batch, selected = self._issued
            self._issued = None
            gate = self._gate
            releases, acknowledgements = [], []
            history, ledger = preview.job_history, preview.reservation_history

            def check_evidence():
                current, h, l = self._evidence()
                if h != history or l != ledger:
                    raise ValueError("Settlement evidence changed; review again.")
                return current

            # Acquire every selected lifetime lock before any durable change.
            # Failure to acquire either lock cannot partially settle the batch.
            with ExitStack() as stack:
                leases = {kind: stack.enter_context(gate.hold_engine(kind))
                          for kind in sorted({item.kind for item in preview.items})}
                if self._collect(batch, selected) != preview:
                    raise ValueError("Settlement evidence changed; review again.")
                for item in preview.items:
                    with gate._worker_admission(leases[item.kind]) as admission, gate._guard:
                        current = check_evidence()
                        owner = item.ownership
                        # This path adopts stopped records only. Never recover
                        # a started record, even if its former worker joined.
                        row = admission._row(current, owner.job_id)
                        if row.job.state != "stopped":
                            raise ValueError("Exact durable stopped outcome required.")
                        token = admission.recover_reviewed(
                            current, owner.job_id, owner.attempt_id,
                            owner.reservation_id, reason=reason,
                            writes_stopped=True, confirmed=True)
                        check_evidence()
                        if item.release_pending:
                            released = admission.release_stopped(
                                token, reason=reason, writes_stopped=True, confirmed=True)
                            releases.append(released)
                            ledger = (*ledger, released.saved)
                            check_evidence()
                        acknowledged = admission.acknowledge_release(
                            token, reason=reason, confirmed=True)
                        acknowledgements.append(acknowledged)
                        history = (*history, acknowledged.saved)
                        check_evidence()
            return SettlementResult(preview.items, tuple(releases), tuple(acknowledgements))
