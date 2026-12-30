"""Bounded reviewed synthetic download/publication run; no automatic settlement.

One exact issued review authorizes one download and optionally its verified
publication. Both engine lifetimes exclude competing cooperating writers
during download; exact durable history must contain only that start/stop.
Publication independently revalidates the completed seal. A pause or action
limit stops at the next safe boundary, never releases capacity or retries.
"""
from dataclasses import dataclass, replace
from threading import Event, RLock

from .dual_engine_batch import _check_workers, _plan, _snapshot
from .dual_engine_lifetime_gate import DualEngineLifetimeGate
from .dual_engine_planner import SchedulingPlan
from .dual_linked_queue_handoff import ReviewedLinkedQueueHandoff
from .dual_synthetic_finalization import DualPublicationInspection, DualSyntheticFinalizer
from .synthetic_transfer import DualTransferDescriptor, SyntheticTransfer, TransferResult, _dual_start_reason
from .zip_fixture import review_zip_fixture


@dataclass(frozen=True)
class LinkedDownloadRunReview:
    plan: SchedulingPlan
    descriptor: DualTransferDescriptor
    extraction_job_id: str
    max_actions: int


@dataclass(frozen=True)
class LinkedDownloadRunResult:
    stage: str
    descriptor: DualTransferDescriptor
    transfer: TransferResult | None
    publication: DualPublicationInspection | None = None
    error: str | None = None


class ReviewedLinkedDownloadRun:
    """Single-use bounded run ending before separately attested settlement."""

    def __init__(self, gate, transfer, extraction_job_id, *, max_actions,
                 chunk_size=64 * 1024, development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit development-only linked run required.")
        if type(gate) is not DualEngineLifetimeGate or type(transfer) is not SyntheticTransfer:
            raise ValueError("Exact dual gate and synthetic transfer required.")
        if type(max_actions) is not int or max_actions not in (1, 2):
            raise ValueError("Explicit action bound of one or two required.")
        if (type(extraction_job_id) is not str or not extraction_job_id
                or extraction_job_id != extraction_job_id.strip()
                or extraction_job_id == transfer._job_id):
            raise ValueError("Distinct exact extraction identity required.")
        self._gate, self._transfer = gate, transfer
        self._extraction_job_id = extraction_job_id
        self._max_actions, self._chunk_size = max_actions, chunk_size
        self._issued = None
        self._consumed = False
        self._pause = Event()
        self._lock = RLock()

    def request_pause(self):
        """Prevent further dispatch at a safe action boundary; no mid-write cancellation."""
        self._pause.set()

    def _review_held(self):
        gate, worker = self._gate, self._transfer
        plan = _plan(gate)
        evidence = _snapshot(gate, plan)
        if (plan.blockers or not plan.proposed or plan.proposed[0].job.kind != "download"
                or plan.proposed[0].job.demand.job_id != worker._job_id):
            raise ValueError("Exact unblocked first FIFO download required.")
        row = plan.proposed[0]
        _check_workers(gate, (row,), (worker,), self._chunk_size)
        descriptor = worker.dual_descriptor
        archive = review_zip_fixture(worker._payload, development_mode=True)
        if tuple(worker._folder.iterdir()):
            raise FileExistsError("Existing transfer fixture artifacts must be preserved.")
        extract = next((r for r in plan.rows if r.job.demand.job_id == self._extraction_job_id), None)
        if extract is None or extract.job.kind != "extract" or extract.job.state not in ("queued", "reserved"):
            raise ValueError("Exact queued or reserved extraction required.")
        budget = row.job.demand.output
        if budget.bytes_required is None or budget.bytes_required < descriptor.byte_count:
            raise ValueError("Publication exceeds reserved output byte budget.")
        demand = extract.job.demand
        if demand.download.volume_id != budget.volume_id or demand.download.bytes_required != 0:
            raise ValueError("Linked extraction input volume or byte budget mismatch.")
        for role in ("output", "scratch"):
            size = getattr(demand, role).bytes_required
            if size is None or size < archive.expanded_bytes:
                raise ValueError(f"Linked extraction exceeds {role} byte budget.")
        if _snapshot(gate, plan) != evidence:
            raise ValueError("Linked run evidence changed; review again.")
        return LinkedDownloadRunReview(plan, descriptor, self._extraction_job_id,
                                       self._max_actions), evidence

    def review(self):
        with self._lock:
            self._issued = None
            if self._consumed or self._pause.is_set():
                raise RuntimeError("Linked run consumed or paused; new explicit run required.")
            with self._gate.hold_engine("download"), self._gate.hold_engine("extract"):
                review, evidence = self._review_held()
            self._issued = review, evidence
            return review

    def _after_transfer(self, review, evidence, result):
        gate = self._gate
        current = _plan(gate)
        history, ledger = _snapshot(gate, current)
        before, old_ledger = evidence
        suffix = history[len(before):]
        row = review.plan.proposed[0]
        owner = result.ownership
        started = replace(row.job, state="started", attempt_id=owner.attempt_id)
        stopped = replace(started, state="stopped", outcome="completed")
        if (history[:len(before)] != before or ledger != old_ledger or len(suffix) != 2
                or owner.job_id != row.job.demand.job_id or owner.reservation_id != row.job.reservation_id
                or suffix[0].action != "start" or suffix[0].record != started
                or suffix[0].reason != _dual_start_reason(review.descriptor)
                or suffix[1].action != "stop" or suffix[1].record != stopped
                or any(e.ledger_revision != len(ledger) for e in suffix)
                or result.source_id != review.descriptor.source_id
                or result.bytes_written != review.descriptor.byte_count
                or result.total_bytes != review.descriptor.byte_count):
            raise ValueError("Unexpected linked run history or transfer evidence; reconcile separately.")
        return current, (history, ledger)

    def confirm(self, review, *, confirmed=False):
        if confirmed is not True:
            raise PermissionError("Explicit bounded linked run confirmation required.")
        with self._lock:
            issued = self._issued
            if (self._consumed or type(review) is not LinkedDownloadRunReview
                    or issued is None or review is not issued[0]):
                raise ValueError("Exact current issued linked run review required.")
            self._issued = None
            if self._pause.is_set():
                raise RuntimeError("Linked run paused before dispatch.")
            self._consumed = True
            result = publication = None
            try:
                gate, worker = self._gate, self._transfer
                with gate.hold_engine("download") as lease, gate.hold_engine("extract"):
                    if self._review_held() != issued:
                        raise ValueError("Linked run evidence changed; review again.")
                    if self._pause.is_set():
                        return LinkedDownloadRunResult("paused", review.descriptor, None)
                    result = worker.run_dual(gate, lease, review.plan, confirmed=True,
                                             chunk_size=self._chunk_size)
                    if result.outcome != "completed":
                        return LinkedDownloadRunResult("review_required", review.descriptor,
                                                       result, error=result.error or result.outcome)
                    current, expected = self._after_transfer(review, issued[1], result)
                finalizer = DualSyntheticFinalizer(gate, review.descriptor, result.ownership,
                                                  worker._payload, development_mode=True)
                # Independently re-read the sealed source and its exact post-download
                # histories after releasing the writer lease. No new queue review is
                # accepted as authority for changed history.
                handoff = ReviewedLinkedQueueHandoff(finalizer, self._extraction_job_id,
                                                     development_mode=True)
                stage = handoff.review_next()
                if (stage.stage != "publication_required" or stage.plan != current
                        or _snapshot(gate, current) != expected
                        or handoff._issued is None
                        or (handoff._issued[2].job_history,
                            handoff._issued[2].reservation_history) != expected):
                    raise ValueError("Publication handoff evidence changed; reconcile separately.")
                if self._pause.is_set() or review.max_actions == 1:
                    return LinkedDownloadRunResult("publication_required", review.descriptor, result)
                publication = handoff.confirm_next(stage, confirmed=True)
                if (publication.status != "validated_final"
                        or _snapshot(gate, current) != expected):
                    raise ValueError("Publication outcome requires separate review.")
                return LinkedDownloadRunResult("download_settlement_required",
                                               review.descriptor, result, publication)
            except Exception as exc:
                # Do not erase joined outcome evidence or fabricate a stop on error.
                return LinkedDownloadRunResult("review_required", review.descriptor,
                    result, publication, type(exc).__name__ + ": " + str(exc))
