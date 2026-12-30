"""Read-only reconciliation of durable claims against explicit job evidence.

A snapshot is supplied by a trusted, quiesced caller, not discovered here.
No state implies that a writer has actually stopped; no automatic release,
job resumption, filesystem probe, or production scheduler integration.
"""
from dataclasses import dataclass
from uuid import UUID

from .storage_reservation import Reservation, StorageDemand


def _canonical_uuid(value):
    if type(value) is not str or str(UUID(value)) != value:
        raise ValueError("Exact canonical UUID required.")
    return value


@dataclass(frozen=True)
class JobEvidence:
    demand: StorageDemand
    reservation_id: str | None
    writer_state: str

    def __post_init__(self):
        if type(self.demand) is not StorageDemand:
            raise ValueError("Exact job demand evidence required.")
        if self.reservation_id is not None:
            _canonical_uuid(self.reservation_id)
        if type(self.writer_state) is not str or self.writer_state not in (
                "pending", "running", "stopped", "unknown"):
            raise ValueError("Explicit supported writer state required.")


@dataclass(frozen=True)
class JobSnapshot:
    store_id: str
    scope: str
    revision: int
    complete: bool
    jobs: tuple[JobEvidence, ...]

    def __post_init__(self):
        _canonical_uuid(self.store_id)
        if type(self.scope) is not str or not self.scope.strip():
            raise ValueError("Explicit job snapshot scope required.")
        if type(self.revision) is not int or not 0 <= self.revision <= 2**64 - 1:
            raise ValueError("Explicit unsigned job snapshot revision required.")
        if type(self.complete) is not bool or type(self.jobs) is not tuple or any(
                type(job) is not JobEvidence for job in self.jobs):
            raise ValueError("Explicit completeness and immutable job evidence required.")
        job_ids = [job.demand.job_id for job in self.jobs]
        claim_ids = [job.reservation_id for job in self.jobs if job.reservation_id is not None]
        if len(set(job_ids)) != len(job_ids) or len(set(claim_ids)) != len(claim_ids):
            raise ValueError("Duplicate job or reservation references in snapshot.")


@dataclass(frozen=True)
class JobReconciliationRow:
    job_id: str
    reservation: Reservation | None
    job: JobEvidence | None
    status: str
    release_review_available: bool


@dataclass(frozen=True)
class JobReconciliationReport:
    snapshot: JobSnapshot
    history_revision: int
    rows: tuple[JobReconciliationRow, ...]


def reconcile_job_evidence(snapshot, *, store_id, scope, history_revision, outstanding):
    """Compare exact stable IDs and role budgets, never just aggregate bytes."""
    if type(snapshot) is not JobSnapshot or (snapshot.store_id, snapshot.scope) != (store_id, scope):
        raise ValueError("Job snapshot does not match the exact reservation store and scope.")
    by_job = {job.demand.job_id: job for job in snapshot.jobs}
    by_claim = {job.reservation_id: job for job in snapshot.jobs if job.reservation_id is not None}
    claims = {claim.demand.job_id: claim for claim in outstanding}
    rows = []
    for job_id in sorted(set(by_job) | set(claims)):
        job, claim = by_job.get(job_id), claims.get(job_id)
        if claim is None:
            status = ("missing_reservation" if job.reservation_id is not None else
                      "unreserved_running" if job.writer_state == "running" else "unreserved_job")
        elif claim.reservation_id in by_claim and by_claim[claim.reservation_id] != job:
            status = "conflicting_job_reference"
        elif job is None:
            status = "orphan_claim" if snapshot.complete else "job_evidence_unavailable"
        elif job.reservation_id != claim.reservation_id:
            status = "reservation_id_mismatch"
        elif job.demand != claim.demand:
            status = "demand_mismatch"
        else:
            status = "matched_" + job.writer_state
        rows.append(JobReconciliationRow(job_id, claim, job, status,
                    snapshot.complete and status == "matched_stopped"))
    return JobReconciliationReport(snapshot, history_revision, tuple(rows))
