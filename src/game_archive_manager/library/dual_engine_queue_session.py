"""Bounded successive reviewed synthetic batches with explicit settlement.

A session binds an exact initial reserved-worker catalog and durable histories.
Each batch requires a fresh issued review and confirmation. Each settlement
requires an independent stopped-write attestation and separate confirmation.
Unexpected history, unresolved outcomes or a partial settlement halt the
session for manual reconciliation; no silent retries, new workers, capacity
reservation, real input, unattended queue loop or production activation.
"""
from dataclasses import dataclass, replace
from threading import Event, RLock

from .dual_engine_batch import (
    _check_workers, _plan, _snapshot, run_reviewed_batch,
)
from .dual_engine_lifetime_gate import DualEngineLifetimeGate
from .dual_engine_planner import SchedulingPlan
from .dual_engine_settlement import ReviewedBatchSettlement
from .synthetic_transfer import SyntheticTransfer, TransferResult
from .synthetic_extraction import SyntheticExtraction, ExtractionResult

MAX_SESSION_BATCHES = 32
MAX_SESSION_WORKERS = 64


@dataclass(frozen=True)
class QueueReview:
    plan: SchedulingPlan
    status: str
    batch_number: int
    job_ids: tuple[str, ...]


class ReviewedQueueSession:
    """Stepwise, explicitly confirmed coordinator for reserved fixture jobs."""

    def __init__(self, gate, workers, *, max_batches, development_mode=False,
                 chunk_size=64 * 1024):
        if development_mode is not True:
            raise PermissionError("Explicit development-only queue session required.")
        if type(gate) is not DualEngineLifetimeGate:
            raise ValueError("Exact dual engine gate required.")
        if type(max_batches) is not int or not 1 <= max_batches <= MAX_SESSION_BATCHES:
            raise ValueError("Explicit bounded batch count required.")
        if (type(workers) is not tuple or not 1 <= len(workers) <= MAX_SESSION_WORKERS
                or any(type(w) not in (SyntheticTransfer, SyntheticExtraction)
                       for w in workers)):
            raise ValueError("Exact bounded synthetic worker catalog required.")
        gate._check()
        ids = tuple(w._job_id for w in workers)
        if len(set(ids)) != len(ids):
            raise ValueError("Distinct worker job identities required.")
        initial = _plan(gate)
        history = _snapshot(gate, initial)
        by_id = {r.job.demand.job_id: r for r in initial.rows}
        if any(j not in by_id or by_id[j].job.state != "reserved" for j in ids):
            raise ValueError("Exact reserved worker jobs required.")
        _check_workers(gate, tuple(by_id[j] for j in ids), workers, chunk_size)
        if _snapshot(gate, initial) != history:
            raise ValueError("Queue evidence changed during catalog review.")
        self._gate = gate
        self._workers = dict(zip(ids, workers, strict=True))
        self._expected = history
        self._max_batches = max_batches
        self._chunk_size = chunk_size
        self._batch_count = 0
        self._phase = "ready"
        self._issued = None
        self._settlement = ReviewedBatchSettlement(gate, development_mode=True)
        self._settlement_preview = None
        self._last_batch = None
        self._last_settlement = None
        self._lock = RLock()
        self._pause_requested = Event()

    @property
    def phase(self):
        return self._phase

    @property
    def batch_count(self):
        return self._batch_count

    @property
    def last_batch(self):
        return self._last_batch

    @property
    def last_settlement(self):
        return self._last_settlement

    def _halt(self):
        self._phase = "review_required"
        self._issued = None
        self._settlement_preview = None

    def _current(self):
        try:
            current = _plan(self._gate)
            if _snapshot(self._gate, current) != self._expected:
                raise ValueError("Queue evidence changed outside this session; review again.")
            return current
        except BaseException:
            self._halt()
            raise

    def review_next(self):
        """Review exact FIFO proposals without admitting or releasing anything."""
        with self._lock:
            if self._phase != "ready":
                raise RuntimeError("Queue session is not ready for a new batch.")
            self._issued = None
            current = self._current()
            ids = tuple(r.job.demand.job_id for r in current.proposed)
            remaining = tuple(r for r in current.rows
                              if r.job.state in ("queued", "reserved", "started", "stopped"))
            if current.blockers:
                status = "reconciliation_required"
            elif not remaining:
                status = "complete"
            elif self._pause_requested.is_set():
                status = "paused"
            elif self._batch_count >= self._max_batches:
                status = "batch_limit"
            elif not ids:
                status = "awaiting_reservation"
            elif any(j not in self._workers for j in ids):
                status = "unregistered_candidate"
            else:
                status = "ready"
            review = QueueReview(current, status, self._batch_count + 1, ids)
            if status == "ready":
                self._issued = review
            return review

    def _verify_batch(self, review, result):
        """Accept only the exact expected start/stop appends from this batch."""
        gate = self._gate
        current = _plan(gate)
        history, ledger = _snapshot(gate, current)
        before, old_ledger = self._expected
        suffix = history[len(before):]
        if (history[:len(before)] != before or ledger != old_ledger
                or result.reviewed != review.plan
                or len(result.attempts) != len(review.job_ids)
                or len(suffix) != 2 * len(review.job_ids)):
            raise ValueError("Unexpected batch history; reconcile separately.")
        by_id = dict(zip(review.job_ids, review.plan.proposed, strict=True))
        for expected_id, attempt in zip(review.job_ids, result.attempts, strict=True):
            row = by_id[expected_id]
            expected_type = TransferResult if row.job.kind == "download" else ExtractionResult
            outcome = attempt.result
            if (attempt.job_id != expected_id or attempt.kind != row.job.kind
                    or attempt.error is not None or type(outcome) is not expected_type
                    or outcome.outcome != "completed"):
                raise ValueError("Batch contains a noncompleted or unresolved outcome.")
            owner = outcome.ownership
            if (owner.job_id != expected_id
                    or owner.reservation_id != row.job.reservation_id):
                raise ValueError("Exact batch attempt identity required.")
            events = tuple(e for e in suffix if e.record.demand.job_id == expected_id)
            started = replace(row.job, state="started", attempt_id=owner.attempt_id)
            stopped = replace(started, state="stopped", outcome="completed")
            if (len(events) != 2 or events[0].action != "start"
                    or events[0].record != started or events[1].action != "stop"
                    or events[1].record != stopped
                    or any(e.ledger_revision != len(ledger) for e in events)):
                raise ValueError("Exact durable batch transitions required.")
        self._expected = history, ledger

    def run_next(self, review, *, confirmed=False):
        """Run only the exact issued ready review; do not settle any claims."""
        if confirmed is not True:
            raise PermissionError("Explicit next-batch confirmation required.")
        with self._lock:
            if (self._phase != "ready" or type(review) is not QueueReview
                    or review is not self._issued or review.status != "ready"):
                raise ValueError("Exact current issued ready queue review required.")
            if self._pause_requested.is_set():
                self._issued = None
                raise RuntimeError("Queue admission paused; explicitly resume and review again.")
            if self._current() != review.plan:
                self._halt()
                raise ValueError("Queue evidence changed; review again.")
            self._issued = None
            self._phase = "running"
            self._batch_count += 1
            self._last_settlement = None
            try:
                result = run_reviewed_batch(
                    self._gate, review.plan,
                    tuple(self._workers[j] for j in review.job_ids),
                    development_mode=True, confirmed=True, chunk_size=self._chunk_size)
                self._last_batch = result
                if any(a.error is not None or a.result is None
                       or a.result.outcome != "completed" for a in result.attempts):
                    self._halt()
                    return result
                self._verify_batch(review, result)
                self._phase = "awaiting_settlement"
                return result
            except BaseException:
                self._halt()
                raise

    def review_settlement(self):
        """Review all successful stopped attempts from the last joined batch."""
        with self._lock:
            if self._phase != "awaiting_settlement":
                raise RuntimeError("No completed joined batch awaiting settlement.")
            self._current()
            try:
                preview = self._settlement.preview(
                    self._last_batch, tuple(a.job_id for a in self._last_batch.attempts))
                if (preview.job_history, preview.reservation_history) != self._expected:
                    raise ValueError("Settlement evidence changed; review again.")
                if not all(item.release_pending for item in preview.items):
                    raise ValueError("Unexpected preexisting release; reconcile separately.")
                self._settlement_preview = preview
                return preview
            except BaseException:
                self._halt()
                raise

    def confirm_settlement(self, preview, *, reason, writes_stopped=False, confirmed=False):
        """Separate explicit operation; never infer quiescence from lock release."""
        if confirmed is not True or writes_stopped is not True:
            raise PermissionError("Independent stopped-write attestation and confirmation required.")
        with self._lock:
            if (self._phase != "awaiting_settlement" or self._settlement_preview is None
                    or preview is not self._settlement_preview):
                raise ValueError("Exact current issued queue settlement preview required.")
            self._current()
            self._settlement_preview = None
            self._phase = "settling"
            try:
                before, ledger = self._expected
                result = self._settlement.confirm(
                    preview, reason=reason, writes_stopped=True, confirmed=True)
                self._last_settlement = result
                expected = ((*before, *(r.saved for r in result.acknowledgements)),
                            (*ledger, *(r.saved for r in result.releases)))
                current = _plan(self._gate)
                if (_snapshot(self._gate, current) != expected
                        or result.items != preview.items
                        or len(result.releases) != len(preview.items)
                        or len(result.acknowledgements) != len(preview.items)):
                    raise ValueError("Unexpected settlement evidence; reconcile separately.")
                self._expected = expected
                self._phase = "ready"
                return result
            except BaseException:
                self._halt()
                raise

    @property
    def pause_requested(self):
        return self._pause_requested.is_set()

    def request_pause(self):
        """Nonblocking request to stop future batches, not interrupt writers.

        An already admitted call may finish and may be explicitly settled.
        The request is safe while run_next holds its session lock. A pause
        never creates a durable stop, releases storage or authorizes retry.
        """
        self._pause_requested.set()

    def resume(self, *, confirmed=False):
        """Resume only at a ready boundary with unchanged durable evidence."""
        if confirmed is not True:
            raise PermissionError("Explicit queue resume confirmation required.")
        with self._lock:
            if self._phase != "ready" or not self._pause_requested.is_set():
                raise RuntimeError("Queue is not paused at a ready boundary.")
            self._current()
            self._issued = None
            self._pause_requested.clear()

    def close(self):
        """Stop future admissions at a safe call boundary; never release claims."""
        with self._lock:
            self._issued = None
            self._settlement_preview = None
            self._phase = "closed"
