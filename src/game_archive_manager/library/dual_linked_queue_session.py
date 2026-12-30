"""Bounded successive synthetic linked pairs; one explicitly reviewed action at a time.

The catalog is fixed and already reserved. A session accepts only the exact
expected durable appends from its own actions. It cannot reserve, retry, recover,
release automatically, use actual archive inputs or enable production storage.
"""
from dataclasses import dataclass, replace
from threading import Event, RLock

from .dual_engine_batch import _check_workers, _plan, _snapshot
from .dual_engine_lifetime_gate import DualEngineLifetimeGate
from .dual_engine_planner import SchedulingPlan
from .dual_linked_download_run import ReviewedLinkedDownloadRun
from .dual_linked_queue_handoff import ReviewedLinkedQueueHandoff
from .dual_linked_settlement import ReviewedLinkedSettlement
from .dual_synthetic_finalization import DualSyntheticFinalizer
from .synthetic_extraction import ExtractionResult, _start_reason
from .synthetic_transfer import SyntheticTransfer
from .zip_fixture import review_zip_fixture


MAX_LINKED_PAIRS = 8
_SETTLEMENT = ("download_settlement_required", "extraction_settlement_required")


@dataclass(frozen=True)
class LinkedSessionReview:
    plan: SchedulingPlan
    pair_number: int
    download_job_id: str | None
    extraction_job_id: str | None
    stage: str


class ReviewedLinkedQueueSession:
    """Stepwise coordinator for an ordered tuple of (synthetic transfer, extract ID)."""

    def __init__(self, gate, pairs, *, development_mode=False, chunk_size=64 * 1024):
        if development_mode is not True:
            raise PermissionError("Explicit development-only linked queue required.")
        if type(gate) is not DualEngineLifetimeGate:
            raise ValueError("Exact dual gate required.")
        if (type(pairs) is not tuple or not 1 <= len(pairs) <= MAX_LINKED_PAIRS
                or any(type(pair) is not tuple or len(pair) != 2
                       or type(pair[0]) is not SyntheticTransfer
                       or type(pair[1]) is not str or not pair[1]
                       or pair[1] != pair[1].strip() for pair in pairs)):
            raise ValueError("Exact bounded ordered pair catalog required.")
        gate._check()
        ids = tuple(j for worker, extract in pairs for j in (worker._job_id, extract))
        if len(set(ids)) != len(ids):
            raise ValueError("Distinct catalog job identities required.")
        plan = _plan(gate)
        evidence = _snapshot(gate, plan)
        rows = {r.job.demand.job_id: r for r in plan.rows}
        if any(j not in rows or rows[j].job.state != "reserved" or rows[j].claim is None
               for j in ids):
            raise ValueError("Every catalog job must already be reserved.")
        for worker, extract_id in pairs:
            download, extract = rows[worker._job_id], rows[extract_id]
            if download.job.kind != "download" or extract.job.kind != "extract":
                raise ValueError("Exact linked download/extraction kinds required.")
            _check_workers(gate, (download,), (worker,), chunk_size)
            archive = review_zip_fixture(worker._payload, development_mode=True)
            budget = download.job.demand.output
            demand = extract.job.demand
            if (budget.bytes_required is None or budget.bytes_required < worker.dual_descriptor.byte_count
                    or demand.download.volume_id != budget.volume_id or demand.download.bytes_required != 0
                    or any(getattr(demand, role).bytes_required is None
                           or getattr(demand, role).bytes_required < archive.expanded_bytes
                           for role in ("output", "scratch"))):
                raise ValueError("Catalog linked volume or byte budget mismatch.")
            if tuple(worker._folder.iterdir()):
                raise FileExistsError("Existing transfer artifacts must be preserved.")
        if _snapshot(gate, plan) != evidence:
            raise ValueError("Catalog evidence changed; review again.")
        self._gate, self._pairs, self._chunk_size = gate, pairs, chunk_size
        self._expected = evidence
        self._index, self._stage = 0, "download_ready"
        self._issued = self._finalizer = None
        self._last_result = None
        self._lock = RLock()
        self._pause = Event()

    @property
    def stage(self):
        return self._stage

    @property
    def completed_pairs(self):
        return self._index

    @property
    def last_result(self):
        return self._last_result

    def _halt(self):
        self._issued = None
        self._stage = "review_required"

    def _current(self):
        try:
            plan = _plan(self._gate)
            if _snapshot(self._gate, plan) != self._expected:
                raise ValueError("Linked session history changed; reconcile separately.")
            return plan
        except BaseException:
            self._halt()
            raise

    def _view(self, plan, stage):
        if self._index == len(self._pairs):
            return LinkedSessionReview(plan, self._index, None, None, stage)
        worker, extract = self._pairs[self._index]
        return LinkedSessionReview(plan, self._index + 1, worker._job_id, extract, stage)

    @staticmethod
    def _first(plan, job_id):
        remaining = tuple(r for r in plan.rows if r.job.state in ("queued", "reserved", "started", "stopped"))
        return (not plan.blockers and bool(remaining) and bool(plan.proposed)
                and remaining[0] == plan.proposed[0] and remaining[0].job.demand.job_id == job_id)

    def _handoff(self):
        return ReviewedLinkedQueueHandoff(self._finalizer, self._pairs[self._index][1],
                                           development_mode=True)

    def _stage_check(self, stage):
        handoff = self._handoff()
        review = handoff.review_next()
        if review.stage != stage or review.plan != self._current():
            raise ValueError("Unexpected linked stage; reconcile separately.")
        return handoff, review

    def review_next(self):
        """Review one exact next action; settlement is not dispatch."""
        with self._lock:
            self._issued = None
            if self._stage in ("closed", "review_required"):
                raise RuntimeError("Linked session requires reconciliation or is closed.")
            try:
                plan = self._current()
                if self._stage == "complete":
                    return self._view(plan, "complete")
                if self._pause.is_set() and self._stage not in _SETTLEMENT:
                    return self._view(plan, "paused")
                worker, extract = self._pairs[self._index]
                if self._stage in ("download_ready", "extraction_ready"):
                    jid = worker._job_id if self._stage == "download_ready" else extract
                    if not self._first(plan, jid):
                        return self._view(plan, "out_of_order")
                if self._stage == "download_ready":
                    service = ReviewedLinkedDownloadRun(self._gate, worker, extract, max_actions=1,
                        chunk_size=self._chunk_size, development_mode=True)
                    inner = service.review()
                    if inner.plan != plan or service._issued[1] != self._expected:
                        raise ValueError("Download review evidence changed.")
                elif self._stage in _SETTLEMENT:
                    service = ReviewedLinkedSettlement(self._finalizer, extract, development_mode=True)
                    inner = service.preview()
                    if (inner.review.stage != self._stage or inner.review.plan != plan
                            or (inner.job_history, inner.reservation_history) != self._expected
                            or not inner.item.release_pending):
                        raise ValueError("Unexpected settlement history; reconcile separately.")
                else:
                    service, inner = self._stage_check(self._stage)
                    issued = service._issued
                    if (issued is None or inner.plan != plan
                            or (issued[2].job_history, issued[2].reservation_history) != self._expected):
                        raise ValueError("Linked action review evidence changed.")
                if self._current() != plan:
                    raise ValueError("Linked review became stale.")
                review = self._view(plan, self._stage)
                self._issued = review, service, inner
                return review
            except BaseException:
                self._halt()
                raise

    def _consume(self, review, *, settlement):
        issued = self._issued
        if (type(review) is not LinkedSessionReview or issued is None
                or review is not issued[0] or review.stage != self._stage
                or (review.stage in _SETTLEMENT) != settlement):
            raise ValueError("Exact current issued review for this operation required.")
        self._issued = None
        if not settlement and self._pause.is_set():
            raise RuntimeError("Linked dispatch paused; resume and review again.")
        if self._current() != review.plan:
            self._halt()
            raise ValueError("Linked review changed; reconcile separately.")
        return issued[1:]

    def _verify_extraction(self, plan, worker, result):
        if type(result) is not ExtractionResult or result.outcome != "completed" or result.error is not None:
            raise ValueError("Linked extraction did not complete.")
        row = plan.proposed[0]
        owner = result.ownership
        if owner.job_id != row.job.demand.job_id or owner.reservation_id != row.job.reservation_id:
            raise ValueError("Unexpected extraction ownership.")
        started = replace(row.job, state="started", attempt_id=owner.attempt_id)
        stopped = replace(started, state="stopped", outcome="completed")
        before, old_ledger = self._expected
        current = _plan(self._gate)
        history, ledger = _snapshot(self._gate, current)
        suffix = history[len(before):]
        if (ledger != old_ledger or history[:len(before)] != before or len(suffix) != 2
                or suffix[0].action != "start" or suffix[0].record != started
                or suffix[0].reason != _start_reason(worker._archive, worker._source)
                or suffix[1].action != "stop" or suffix[1].record != stopped
                or any(e.ledger_revision != len(ledger) for e in suffix)):
            raise ValueError("Unexpected extraction history; reconcile separately.")
        self._expected = history, ledger

    def confirm_next(self, review, *, confirmed=False):
        if confirmed is not True:
            raise PermissionError("Explicit linked action confirmation required.")
        with self._lock:
            service, inner = self._consume(review, settlement=False)
            try:
                if self._stage == "download_ready":
                    before = self._expected
                    result = service.confirm(inner, confirmed=True)
                    self._last_result = result
                    if result.stage != "publication_required" or result.transfer is None:
                        self._halt()
                        return result
                    _, self._expected = service._after_transfer(inner, before, result.transfer)
                    worker, _ = self._pairs[self._index]
                    self._finalizer = DualSyntheticFinalizer(self._gate, result.descriptor,
                        result.transfer.ownership, worker._payload, development_mode=True)
                    self._stage_check("publication_required")
                    self._stage = "publication_required"
                elif self._stage == "publication_required":
                    result = service.confirm_next(inner, confirmed=True)
                    self._last_result = result
                    if result.status != "validated_final":
                        raise ValueError("Publication requires separate review.")
                    self._stage_check("download_settlement_required")
                    self._stage = "download_settlement_required"
                elif self._stage == "extraction_ready":
                    worker = service._issued[1]
                    result = service.confirm_next(inner, confirmed=True)
                    self._last_result = result
                    if result.outcome != "completed":
                        self._halt()
                        return result
                    self._verify_extraction(review.plan, worker, result)
                    self._stage_check("extraction_settlement_required")
                    self._stage = "extraction_settlement_required"
                else:
                    raise ValueError("Linked stage is not a dispatch.")
                return result
            except BaseException:
                self._halt()
                raise

    def confirm_settlement(self, review, *, reason, writes_stopped=False, confirmed=False):
        if confirmed is not True or writes_stopped is not True:
            raise PermissionError("Independent stopped-write attestation and confirmation required.")
        with self._lock:
            service, inner = self._consume(review, settlement=True)
            try:
                before, ledger = self._expected
                result = service.confirm(inner, reason=reason, writes_stopped=True, confirmed=True)
                self._last_result = result
                if (result.items != (inner.item,) or len(result.releases) != 1
                        or len(result.acknowledgements) != 1):
                    raise ValueError("Unexpected settlement result.")
                self._expected = ((*before, result.acknowledgements[0].saved),
                                  (*ledger, result.releases[0].saved))
                self._current()
                if self._stage == "download_settlement_required":
                    self._stage = "extraction_ready"
                else:
                    self._stage_check("complete")
                    self._index += 1
                    self._finalizer = None
                    self._stage = "complete" if self._index == len(self._pairs) else "download_ready"
                return result
            except BaseException:
                self._halt()
                raise

    def request_pause(self):
        """Stop future dispatch at action boundaries; explicit settlement remains possible."""
        self._pause.set()

    def resume(self, *, confirmed=False):
        if confirmed is not True:
            raise PermissionError("Explicit linked resume confirmation required.")
        with self._lock:
            if not self._pause.is_set() or self._stage in ("complete", "closed", "review_required"):
                raise RuntimeError("Linked session is not resumable.")
            self._current()
            self._issued = None
            self._pause.clear()

    def close(self):
        with self._lock:
            self._issued = None
            self._stage = "closed"
