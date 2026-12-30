"""Exact verified synthetic finalization source for extraction.

Reads only the fixed output of an explicitly bound fixture finalizer, never
caller paths. Reuses the complete checkpoint and historical job validation.
Evidence is independent of later unrelated journal/ledger revisions.
"""
from dataclasses import dataclass, asdict
from hashlib import sha256

from .cooperative_worker_gate import AttemptOwnership
from .persistent_storage_reservations import _json
from .synthetic_finalization import (
    SyntheticFinalizer, _read_regular, _INTENT, _OUTPUT, _RECEIPT, _METADATA_LIMIT,
)
from .transfer_checkpoints import _identity


@dataclass(frozen=True)
class FinalizedExtractionSource:
    ownership: AttemptOwnership
    checkpoint_store_sha256: str
    checkpoint_revision: int
    stop_revision: int
    input_volume_id: str
    byte_count: int
    archive_sha256: str
    output_identity: tuple[int, int]
    intent_identity: tuple[int, int]
    intent_sha256: str
    receipt_identity: tuple[int, int]
    receipt_sha256: str

    @property
    def fingerprint(self):
        return sha256(_json(asdict(self)).encode("utf-8")).hexdigest()


def _read_source(session, finalizer):
    """Return exact source provenance and actual verified published bytes."""
    session._check()
    if type(finalizer) is not SyntheticFinalizer or finalizer._gate is not session._gate:
        raise ValueError("Exact finalizer bound to the held extraction gate required.")
    book = finalizer._book
    book._check()
    if set(finalizer._artifacts()) != {_INTENT, _OUTPUT, _RECEIPT}:
        raise ValueError("Exact completed finalization artifacts required.")
    plan, oracle = finalizer._evidence(session, require_claim=False)
    last = plan.checkpoint_history[-1]
    owner = last.ownership
    stop, = (e for e in plan.job_history
             if e.action == "stop" and e.record.attempt_id == owner.attempt_id)
    iid, intent = _read_regular(finalizer._path(_INTENT), _METADATA_LIMIT)
    if intent != plan.intent:
        raise ValueError("Finalization intent differs from exact download evidence.")
    oid, data = _read_regular(finalizer.target_path, plan.byte_count)
    if data != oracle or sha256(data).hexdigest() != plan.sha256:
        raise ValueError("Finalized archive bytes differ from the verified download.")
    rid, receipt = _read_regular(finalizer._path(_RECEIPT), _METADATA_LIMIT)
    if receipt != finalizer._receipt(plan, oid):
        raise ValueError("Finalization receipt differs from exact published archive.")
    if (finalizer._evidence(session, require_claim=False)[0] != plan
            or set(finalizer._artifacts()) != {_INTENT, _OUTPUT, _RECEIPT}
            or _read_regular(finalizer._path(_INTENT), len(intent), iid)[1] != intent
            or _read_regular(finalizer.target_path, len(data), oid)[1] != data
            or _read_regular(finalizer._path(_RECEIPT), len(receipt), rid)[1] != receipt):
        raise ValueError("Finalization evidence changed during handoff.")
    return FinalizedExtractionSource(
        owner, sha256(_identity(book.store).encode("utf-8")).hexdigest(),
        last.revision, stop.revision, stop.record.demand.output.volume_id,
        len(data), plan.sha256, oid, iid, sha256(intent).hexdigest(),
        rid, sha256(receipt).hexdigest()), data
