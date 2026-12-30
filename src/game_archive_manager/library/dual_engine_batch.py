"""Explicit reviewed batches of at most two synchronous generated-file workers.

This is a bounded development fixture coordinator, not an unattended queue
runner. It accepts exactly the reviewed FIFO proposals and existing exact
worker objects, starts the older candidate first, then permits a disjoint
opposite-engine candidate only if the first durable start is the sole
intervening history change. The same-handle workers serialize brief admission
and stop commits while retaining independent lifetime locks during file I/O.
Both threads are joined before return. Reservations and any incomplete
artifacts remain for separate explicit reconciliation; no automatic release,
retry, cleanup, recovery, real source, or production activation.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Event

from .dual_engine_lifetime_gate import DualEngineLifetimeGate
from .dual_engine_planner import SchedulingPlan, plan_dual_engine
from .synthetic_transfer import SyntheticTransfer, TransferResult, MAX_CHUNK_BYTES
from .synthetic_extraction import SyntheticExtraction, ExtractionResult

_START_WAIT_SECONDS = 30


@dataclass(frozen=True)
class BatchAttempt:
    kind: str
    job_id: str
    result: TransferResult | ExtractionResult | None
    error: str | None = None


@dataclass(frozen=True)
class ReviewedBatchResult:
    reviewed: SchedulingPlan
    attempts: tuple[BatchAttempt, ...]


def _plan(gate):
    return plan_dual_engine(gate._journal, development_mode=True,
                            max_live_attempts=gate.store.max_live_attempts)


def _snapshot(gate, reviewed):
    with gate._guard, gate._journal._lock:
        evidence = gate._journal._evidence()
        if (_plan(gate) != reviewed or gate._journal._evidence() != evidence
                or len(evidence[0]) != reviewed.journal_revision
                or len(evidence[1]) != reviewed.reservation_revision):
            raise ValueError("Scheduling evidence changed; review again.")
        return evidence


def _check_workers(gate, rows, workers, chunk_size):
    if type(workers) is not tuple or len(workers) != len(rows):
        raise ValueError("Exact ordered reviewed worker tuple required.")
    if type(chunk_size) is not int or not 0 < chunk_size <= MAX_CHUNK_BYTES:
        raise ValueError("Positive bounded chunk size required.")
    for row, worker in zip(rows, workers, strict=True):
        job = row.job
        if job.kind == "download":
            if (type(worker) is not SyntheticTransfer
                    or worker._gate_store != gate.store
                    or worker._job_id != job.demand.job_id
                    or worker.checkpoint_store is not None
                    or worker._range_reader is not None):
                raise ValueError("Exact standalone reviewed download fixture required.")
            worker._preflight(gate, chunk_size, None, None)
            if worker._job(gate, state="reserved") != job:
                raise ValueError("Download job evidence changed; review again.")
        else:
            if (type(worker) is not SyntheticExtraction or worker._gate is not gate
                    or worker._job_id != job.demand.job_id
                    or worker._source is not None or worker._finalizer is not None):
                raise ValueError("Exact standalone reviewed extraction fixture required.")
            for role in ("output", "scratch"):
                size = getattr(job.demand, role).bytes_required
                if size is None or size < worker._archive.expanded_bytes:
                    raise ValueError(f"Synthetic extraction exceeds {role} byte budget.")


def _after_first_start(gate, reviewed, initial, first, second):
    """Recheck precisely one permitted durable append, not a new queue review."""
    with gate._guard, gate._journal._lock:
        history, ledger = gate._journal._evidence()
        current = _plan(gate)
        if (gate._journal._evidence() != (history, ledger)
                or ledger != initial[1] or len(history) != len(initial[0]) + 1
                or history[:-1] != initial[0]):
            raise ValueError("Unreviewed history changed before opposite-engine admission.")
        event = history[-1]
        record = event.record
        if (event.action != "start" or record.state != "started"
                or record.kind != first.job.kind or record.demand != first.job.demand
                or record.reservation_id != first.job.reservation_id
                or current.journal_revision != reviewed.journal_revision + 1
                or current.reservation_revision != reviewed.reservation_revision
                or current.blockers != (f"unresolved_attempt:{first.job.demand.job_id}",)):
            raise ValueError("Exact first durable start evidence required.")
        row = next((r for r in current.rows if r.job.demand.job_id == second.job.demand.job_id), None)
        if (row is None or row.job != second.job or row.claim != second.claim
                or row.volumes != second.volumes or row.queue_revision != second.queue_revision):
            raise ValueError("Opposite-engine candidate changed; review again.")
        return current


def run_reviewed_batch(gate, reviewed, workers, *, development_mode=False,
                       confirmed=False, chunk_size=64 * 1024):
    """Run one explicitly confirmed FIFO batch and return joined outcomes.

    A worker exception becomes review-required evidence, never a fabricated
    stop or released reservation. If the first candidate fails before its
    start callback, the second is not admitted. No caller callbacks are run.
    """
    if development_mode is not True or confirmed is not True:
        raise PermissionError("Explicit development batch opt-in and confirmation required.")
    if type(gate) is not DualEngineLifetimeGate or type(reviewed) is not SchedulingPlan:
        raise ValueError("Exact dual gate and reviewed scheduling plan required.")
    gate._check()
    rows = reviewed.proposed
    if (reviewed.blockers or not 1 <= len(rows) <= 2
            or len({r.job.kind for r in rows}) != len(rows)):
        raise ValueError("One or two exact unblocked FIFO proposals required.")
    initial = _snapshot(gate, reviewed)
    _check_workers(gate, rows, workers, chunk_size)
    if _snapshot(gate, reviewed) != initial:
        raise ValueError("Scheduling evidence changed during worker review.")

    def refused(row, exc):
        return BatchAttempt(row.job.kind, row.job.demand.job_id, None,
                            type(exc).__name__ + ": " + str(exc))

    def run(row, worker, expected, on_progress=None):
        try:
            with gate.hold_engine(row.job.kind) as lease:
                if type(worker) is SyntheticTransfer:
                    result = worker.run_dual(gate, lease, expected, confirmed=True,
                                             chunk_size=chunk_size, on_progress=on_progress)
                else:
                    preview = worker.preview_dual(lease)
                    if worker._issued[2] != expected:
                        raise ValueError("Extraction batch evidence changed; review again.")
                    result = worker.confirm_dual(lease, preview, confirmed=True,
                                                 on_progress=on_progress)
                return BatchAttempt(row.job.kind, row.job.demand.job_id, result)
        except Exception as exc:
            return refused(row, exc)

    if len(rows) == 1:
        return ReviewedBatchResult(reviewed, (run(rows[0], workers[0], reviewed),))

    first_ready, first_started, second_ready = Event(), Event(), Event()

    def first_progress(_):
        first_started.set()
        first_ready.set()
        if not second_ready.wait(_START_WAIT_SECONDS):
            raise RuntimeError("Opposite-engine startup did not finish within the fixture bound.")

    def second_progress(_):
        second_ready.set()

    def first_worker():
        try:
            return run(rows[0], workers[0], reviewed, first_progress)
        finally:
            first_ready.set()

    def second_worker():
        try:
            if not first_ready.wait(_START_WAIT_SECONDS):
                raise RuntimeError("First-engine startup did not finish within the fixture bound.")
            if not first_started.is_set():
                raise RuntimeError("First engine did not establish live started ownership.")
            current = _after_first_start(gate, reviewed, initial, rows[0], rows[1])
            return run(rows[1], workers[1], current, second_progress)
        except Exception as exc:
            return refused(rows[1], exc)
        finally:
            second_ready.set()

    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="gam-fixture-batch") as pool:
        first = pool.submit(first_worker)
        second = pool.submit(second_worker)
        results = first.result(), second.result()
    return ReviewedBatchResult(reviewed, results)
