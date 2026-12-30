"""Verified finalized dual download source for bounded linked ZIP extraction.

Only fixed synthetic artifacts under both exact cooperating engine lifetimes.
No arbitrary paths, discovery, claim release or native volume approval.
"""
from dataclasses import asdict, dataclass
from hashlib import sha256

from .cooperative_worker_gate import AttemptOwnership
from .dual_synthetic_finalization import DualSyntheticFinalizer
from .persistent_storage_reservations import _json
from .synthetic_finalization import _INTENT, _OUTPUT, _RECEIPT, _METADATA_LIMIT, _read_regular


@dataclass(frozen=True)
class DualFinalizedExtractionSource:
    ownership: AttemptOwnership
    gate_id: str
    transfer_descriptor_sha256: str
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


def _read_dual_source(gate, held, finalizer):
    """Bind actual published bytes and immutable publication provenance."""
    if type(finalizer) is not DualSyntheticFinalizer or finalizer._gate is not gate:
        raise ValueError("Exact dual finalizer bound to the held gate required.")
    names = {_INTENT, _OUTPUT, _RECEIPT}
    if set(finalizer._artifacts()) != names:
        raise ValueError("Exact completed dual publication artifacts required.")
    plan, oracle = finalizer._evidence(held, require_claim=False)
    owner = finalizer._owner
    stop, = (e for e in plan.job_history
             if e.action == "stop" and e.record.attempt_id == owner.attempt_id)
    iid, intent = _read_regular(finalizer._path(_INTENT), _METADATA_LIMIT)
    oid, data = _read_regular(finalizer.target_path, plan.byte_count)
    rid, receipt = _read_regular(finalizer._path(_RECEIPT), _METADATA_LIMIT)
    if (intent != plan.intent or data != oracle
            or sha256(data).hexdigest() != plan.sha256
            or receipt != finalizer._receipt(plan, oid)):
        raise ValueError("Dual publication intent, bytes or receipt mismatch.")
    if (finalizer._evidence(held, require_claim=False)[0] != plan
            or set(finalizer._artifacts()) != names
            or _read_regular(finalizer._path(_INTENT), len(intent), iid)[1] != intent
            or _read_regular(finalizer.target_path, len(data), oid)[1] != data
            or _read_regular(finalizer._path(_RECEIPT), len(receipt), rid)[1] != receipt):
        raise ValueError("Dual publication evidence changed during source read.")
    return DualFinalizedExtractionSource(
        owner, gate.store.gate_id,
        sha256(_json(asdict(finalizer._descriptor)).encode("utf-8")).hexdigest(),
        stop.revision, stop.record.demand.output.volume_id, len(data), plan.sha256,
        oid, iid, sha256(intent).hexdigest(), rid, sha256(receipt).hexdigest()), data
