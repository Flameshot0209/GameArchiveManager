"""Read-only dual-engine planning for the isolated fixture job journal.

A proposal is historical advisory evidence, never a dispatch capability. In
particular it does not establish worker quiescence, live capacity, input
availability, or independent writer ownership. The existing gate is unchanged.
"""
from dataclasses import dataclass

from .persistent_job_journal import PersistentJobJournal, JobRecord, _replay as replay_jobs
from .persistent_storage_reservations import _replay as replay_claims
from .storage_reservation import Reservation


@dataclass(frozen=True)
class SchedulingRow:
    job: JobRecord
    queue_revision: int
    claim: Reservation | None
    volumes: tuple[str, ...]
    status: str


@dataclass(frozen=True)
class SchedulingPlan:
    journal_id: str
    reservation_store_id: str
    journal_revision: int
    reservation_revision: int
    rows: tuple[SchedulingRow, ...]
    blockers: tuple[str, ...]
    max_live_attempts: int = 2

    @property
    def proposed(self):
        return tuple(row for row in self.rows if row.status == "proposed")


def _volumes(demand):
    # Zero-byte roles can still read from a volume, notably extraction input.
    return tuple(sorted({demand.download.volume_id, demand.output.volume_id,
                         demand.scratch.volume_id}))


def plan_dual_engine(journal, *, development_mode=False, max_live_attempts=2):
    """Review FIFO heads per kind, proposing at most one per engine.

    A retry joins the tail at its new durable queue event. A queued head
    awaiting reservation is not bypassed. Older eligible heads win shared
    volume conflicts. Unresolved attempts or unmatched claims block all
    proposals; no automatic repair, reservation, or launch is attempted.
    """
    if development_mode is not True:
        raise PermissionError("Explicit development-only scheduler opt-in required.")
    if type(max_live_attempts) is not int or max_live_attempts not in (1, 2):
        raise ValueError("Generated plan requires a one- or two-attempt limit.")
    if type(journal) is not PersistentJobJournal:
        raise ValueError("Exact development job journal required.")
    # Reuse the existing validated pair of histories, not the journal's
    # intentionally incomplete writer-state projection. Two identical reads
    # detect intervening append-only changes, but are not a cross-store lock.
    with journal._lock:
        history, ledger = journal._evidence()
        if journal._evidence() != (history, ledger):
            raise ValueError("Scheduling evidence changed; review again.")
    jobs = replay_jobs(history)
    store = journal.store.reservation_store
    claims = replay_claims(ledger, store.safety_floor_bytes)
    by_job = {claim.demand.job_id: claim for claim in claims}
    current = {job.demand.job_id: job for job in jobs}
    order = {event.record.demand.job_id: event.revision for event in history
             if event.action in ("queue", "retry")}
    blockers = []
    for job in jobs:
        jid = job.demand.job_id
        claim = by_job.get(jid)
        if job.state in ("started", "stopped"):
            blockers.append(f"unresolved_attempt:{jid}")
        if job.state in ("reserved", "started") and (
                claim is None or claim.reservation_id != job.reservation_id
                or claim.demand != job.demand):
            blockers.append(f"reservation_mismatch:{jid}")
    for jid, claim in sorted(by_job.items()):
        job = current.get(jid)
        if (job is None or job.state not in ("reserved", "started", "stopped")
                or job.reservation_id != claim.reservation_id
                or job.demand != claim.demand):
            blockers.append(f"unmatched_claim:{jid}")

    rows = []
    seen_kinds, used_volumes = set(), set()
    proposed_count = 0
    for job in sorted(jobs, key=lambda item: order[item.demand.job_id]):
        jid = job.demand.job_id
        claim = by_job.get(jid)
        volumes = _volumes(job.demand)
        if job.state not in ("queued", "reserved"):
            status = "unresolved" if job.state in ("started", "stopped") else "terminal"
        elif blockers:
            status = "blocked_reconciliation"
        elif job.kind in seen_kinds:
            status = "waiting_fifo"
        else:
            seen_kinds.add(job.kind)
            if job.state == "queued":
                status = "awaiting_reservation"
            elif used_volumes.intersection(volumes):
                status = "waiting_shared_volume"
            elif proposed_count >= max_live_attempts:
                status = "waiting_profile_capacity"
            else:
                status = "proposed"
                proposed_count += 1
                used_volumes.update(volumes)
        rows.append(SchedulingRow(job, order[jid], claim, volumes, status))
    return SchedulingPlan(journal.store.journal_id, store.store_id, len(history),
                          len(ledger), tuple(rows), tuple(blockers), max_live_attempts)


def revalidate_dual_engine_plan(gate, reviewed, *, development_mode=False):
    """Recheck a reviewed advisory plan while holding the existing exclusive gate.

    Does not dispatch or confer worker ownership. A returned plan is historical
    evidence only; the gate is released before returning.
    """
    from .cooperative_worker_gate import CooperativeWorkerGate

    if development_mode is not True:
        raise PermissionError("Explicit development-only scheduler opt-in required.")
    if type(gate) is not CooperativeWorkerGate or type(reviewed) is not SchedulingPlan:
        raise ValueError("Exact worker gate and reviewed scheduling plan required.")
    with gate.hold():
        current = plan_dual_engine(gate._journal, development_mode=True)
        if current != reviewed or not current.proposed:
            raise ValueError("Scheduling plan changed or has no eligible candidates.")
        return current
