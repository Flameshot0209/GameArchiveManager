"""Explicit review/dispatch of one linked synthetic queue lifecycle.

This coordinator does not change the standalone batch/session contract.
It binds one retained finalized-download descriptor and one existing
extraction job. Publication and extraction each require an exact issued
review; settlement is separately attested through the existing gate.
No implicit queue creation, reservation, release, loop, retry or real data.
"""
from dataclasses import dataclass
from threading import RLock

from .cooperative_worker_gate import AttemptOwnership
from .dual_engine_batch import _plan, _snapshot
from .dual_engine_planner import SchedulingPlan
from .dual_extraction_source import DualFinalizedExtractionSource, _read_dual_source
from .dual_synthetic_finalization import DualSyntheticFinalizer
from .extraction_recovery import _DualInspectionSession, _folder, _inspect_held
from .synthetic_extraction import SyntheticExtraction
from .zip_fixture import review_zip_fixture


@dataclass(frozen=True)
class LinkedQueueReview:
    stage: str
    plan: SchedulingPlan
    download_job_id: str
    extraction_job_id: str
    source: DualFinalizedExtractionSource | None = None
    reason: str | None = None


class ReviewedLinkedQueueHandoff:
    """One explicit synthetic pipeline, not an unattended queue runner."""

    def __init__(self, finalizer, extraction_job_id, *, development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit development-only linked queue required.")
        if type(finalizer) is not DualSyntheticFinalizer:
            raise ValueError("Exact retained dual finalizer required.")
        if (type(extraction_job_id) is not str or not extraction_job_id
                or extraction_job_id != extraction_job_id.strip()
                or extraction_job_id == finalizer._owner.job_id):
            raise ValueError("Distinct exact extraction job identity required.")
        self._finalizer = finalizer
        self._gate = finalizer._gate
        self._extraction_job_id = extraction_job_id
        self._issued = None
        self._lock = RLock()

    def _review_held(self, held):
        finalizer, gate = self._finalizer, self._gate
        current = _plan(gate)
        history, ledger = _snapshot(gate, current)
        download_id = finalizer._owner.job_id
        extract_id = self._extraction_job_id
        rows = {row.job.demand.job_id: row for row in current.rows}
        download, extract = rows.get(download_id), rows.get(extract_id)
        if (download is None or download.job.kind != "download"
                or extract is None or extract.job.kind != "extract"):
            raise ValueError("Exact existing linked download and extraction jobs required.")
        publication, oracle = finalizer._evidence(held, require_claim=False)
        if (publication.job_history, publication.reservation_history) != (history, ledger):
            raise ValueError("Linked queue evidence changed; review again.")
        archive = review_zip_fixture(oracle, development_mode=True)
        demand = extract.job.demand
        if (demand.download.volume_id != download.job.demand.output.volume_id
                or demand.download.bytes_required != 0):
            raise ValueError("Extraction input must match the published output volume with zero new input bytes.")
        for role in ("output", "scratch"):
            budget = getattr(demand, role).bytes_required
            if budget is None or budget < archive.expanded_bytes:
                raise ValueError(f"Linked extraction exceeds {role} byte budget.")

        def reviewed(stage, source=None, reason=None, action=None):
            if _snapshot(gate, current) != (history, ledger):
                raise ValueError("Linked queue evidence changed; review again.")
            return (LinkedQueueReview(stage, current, download_id, extract_id, source, reason),
                    (history, ledger), action)

        expected_blockers = {f"unresolved_attempt:{r.job.demand.job_id}"
                             for r in (download, extract)
                             if r.job.state in ("started", "stopped")}
        if set(current.blockers) != expected_blockers:
            return reviewed("review_required", reason="Unrelated unresolved or mismatched queue evidence.")
        if download.job.state == "stopped" and extract.job.state not in ("queued", "reserved"):
            return reviewed("review_required", reason="Extraction began before source settlement.")
        if not finalizer._artifacts():
            if download.job.state != "stopped":
                return reviewed("review_required", reason="Settled source lacks verified publication.")
            action = finalizer._preview_held(held)
            if action != publication:
                raise ValueError("Publication evidence changed; review again.")
            return reviewed("publication_required", action=action)

        source, data = _read_dual_source(gate, held, finalizer)
        if data != oracle:
            raise ValueError("Published source differs from reviewed ZIP.")
        if download.job.state == "stopped":
            return reviewed("download_settlement_required", source,
                            "Independent stopped-write attestation and explicit settlement required.")
        if download.job.state != "finished":
            return reviewed("review_required", source, "Exact settled download required.")
        if extract.job.state == "queued":
            return reviewed("awaiting_reservation", source)
        if extract.job.state == "reserved":
            if not current.proposed or current.proposed[0] != extract:
                return reviewed("waiting_fifo", source)
            return reviewed("extraction_ready", source, action=extract.job)
        if extract.job.state not in ("stopped", "finished") or extract.job.outcome != "completed":
            return reviewed("review_required", source, "Extraction has no durable completed outcome.")
        owner = AttemptOwnership(extract_id, extract.job.reservation_id, extract.job.attempt_id)
        session = _DualInspectionSession(gate, *held)

        def read_source(held_session, value):
            held_session._check()
            return _read_dual_source(gate, held, value)

        inspection = _inspect_held(gate, session, owner, data, archive,
                                   _folder(gate, owner), finalizer, read_source=read_source)
        if inspection.status != "validated_complete":
            return reviewed("review_required", source, inspection.reason)
        if extract.job.state == "stopped":
            return reviewed("extraction_settlement_required", source,
                            "Independent stopped-write attestation and explicit settlement required.")
        return reviewed("complete", source)

    def review_next(self):
        """Read-only stage review; issue actions only for exact actionable stages."""
        with self._lock:
            self._issued = None
            with self._finalizer._held() as held:
                review, evidence, expected = self._review_held(held)
            if review.stage == "publication_required":
                preview = self._finalizer.preview()
                if preview != expected or (preview.job_history, preview.reservation_history) != evidence:
                    raise ValueError("Publication evidence changed; review again.")
                self._issued = (review, self._finalizer, preview)
            elif review.stage == "extraction_ready":
                worker = SyntheticExtraction.from_dual_finalized(
                    self._finalizer, self._extraction_job_id, development_mode=True)
                preview = worker.preview_dual_linked()
                if (preview.job != expected or preview.source != review.source
                        or (preview.job_history, preview.reservation_history) != evidence):
                    raise ValueError("Linked extraction evidence changed; review again.")
                self._issued = (review, worker, preview)
            return review

    def confirm_next(self, review, *, confirmed=False):
        """Dispatch exactly one previously issued action; never settle or chain."""
        if confirmed is not True:
            raise PermissionError("Explicit linked queue action confirmation required.")
        with self._lock:
            issued = self._issued
            if type(review) is not LinkedQueueReview or issued is None or issued[0] is not review:
                raise ValueError("Exact current issued actionable linked queue review required.")
            self._issued = None
            _, service, preview = issued
            if review.stage == "publication_required":
                return service.confirm(preview, confirmed=True)
            if review.stage == "extraction_ready":
                return service.confirm_dual_linked(preview, confirmed=True)
            raise ValueError("Linked queue stage is not actionable.")
