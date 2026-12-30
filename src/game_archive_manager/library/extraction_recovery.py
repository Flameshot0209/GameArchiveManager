"""Read-only restart inspection of exact synthetic extraction attempts.

The journal binds the input digest at start and seals the canonical intent,
receipt and file identities at completed stop. Files and journal are separate
crash domains; incomplete evidence is never promoted to completion. This is
cooperative fixture integrity, not authentication against hostile writers.
No path input, directory scan, cleanup, resumption or claim release.
"""
from dataclasses import dataclass, asdict
from hashlib import sha256
import os
from pathlib import Path

from .cooperative_worker_gate import CooperativeWorkerGate, AttemptOwnership
from .persistent_storage_reservations import _json, _uuid
from .synthetic_finalization import _read_regular
from .synthetic_transfer import _dir_id, _fixture_parent
from .zip_fixture import review_zip_fixture
from .extraction_source import _read_source
from .dual_extraction_source import _read_dual_source
from .dual_synthetic_finalization import DualSyntheticFinalizer

_PREFIX = "gam-extraction-fixture-"
_INTENT = ".extraction.intent.json"
_STAGE = ".extraction.stage"
_RECEIPT = ".extraction.receipt.json"
_METADATA_LIMIT = 65536


@dataclass(frozen=True)
class ExtractionInspection:
    ownership: AttemptOwnership
    status: str
    folder: Path
    outcome: str | None
    reason: str | None = None
    archive_sha256: str | None = None
    member_count: int | None = None
    byte_count: int | None = None


def _encode(value):
    data = _json(value).encode("utf-8")
    if len(data) > _METADATA_LIMIT:
        raise ValueError("Extraction metadata exceeds fixture bounds.")
    return data


def _digest(data):
    return sha256(data).hexdigest()


def _start_reason(archive, source=None):
    if source is None:
        return f"Synthetic ZIP extraction start v2: {archive.archive_sha256}:{archive.archive_bytes}"
    return (f"Synthetic ZIP extraction start v3: {archive.archive_sha256}:"
            f"{archive.archive_bytes}:{source.fingerprint}")


def _folder(gate, owner):
    if (type(owner) is not AttemptOwnership or type(owner.job_id) is not str
            or not owner.job_id or owner.job_id != owner.job_id.strip()):
        raise ValueError("Exact extraction ownership required.")
    _uuid(owner.reservation_id)
    return _fixture_parent(gate) / (_PREFIX + _uuid(owner.attempt_id))


def _history(session, owner):
    session._check()
    journal = session._gate._journal
    with journal._lock:
        evidence = journal._evidence()
    matches = tuple(e for e in evidence[0] if e.record.attempt_id == owner.attempt_id)
    starts = tuple(e for e in matches if e.action == "start")
    stops = tuple(e for e in matches if e.action == "stop")
    if (len(starts) != 1 or len(stops) > 1 or any(
            e.record.kind != "extract" or e.record.demand.job_id != owner.job_id
            or e.record.reservation_id != owner.reservation_id for e in matches)):
        raise ValueError("Exact historical extraction attempt required.")
    return evidence, starts[0], stops[0] if stops else None


def _intent(gate, owner, start, archive, folder_id, source=None):
    value = {
        "version": 2 if source is None else 3, "gate_id": gate.store.gate_id,
        "job_id": owner.job_id, "reservation_id": owner.reservation_id,
        "attempt_id": owner.attempt_id, "start_revision": start.revision,
        "admission_revision": start.record.admission_revision,
        "folder_identity": folder_id, "archive_sha256": archive.archive_sha256,
        "archive_bytes": archive.archive_bytes,
        "members": [{"name": m.name, "byte_count": m.byte_count, "sha256": m.sha256}
                    for m in archive.members],
    }
    if source is not None:
        value["finalized_source"] = asdict(source)
    return _encode(value)


def _receipt(owner, archive, intent, published):
    return _encode({
        "version": 2, "job_id": owner.job_id, "attempt_id": owner.attempt_id,
        "reservation_id": owner.reservation_id, "archive_sha256": archive.archive_sha256,
        "intent_sha256": _digest(intent),
        "members": [{"name": m.name, "byte_count": m.byte_count, "sha256": m.sha256,
                     "identity": published[m.name]} for m in archive.members],
    })


def _stop_reason(intent, intent_id, receipt, receipt_id):
    seal = _encode([_digest(intent), intent_id, _digest(receipt), receipt_id])
    return "Synthetic ZIP extraction completed v2: " + _digest(seal)


def _verified_reason(gate, owner, start, archive, *, expected_folder_id=None, source=None):
    """Independently derive the seal from observed bytes, never trust parsed paths."""
    folder = _folder(gate, owner)
    folder_id = _dir_id(folder)
    if expected_folder_id is not None and folder_id != expected_folder_id:
        raise ValueError("Extraction directory identity changed.")
    expected_names = {m.name for m in archive.members} | {_INTENT, _RECEIPT}

    def check_folder():
        if (_dir_id(folder) != folder_id
                or {p.name for p in folder.iterdir()} != expected_names):
            raise ValueError("Incomplete or conflicting extraction directory.")

    check_folder()
    expected_intent = _intent(gate, owner, start, archive, folder_id, source)
    intent_id, intent = _read_regular(folder / _INTENT, _METADATA_LIMIT)
    if intent != expected_intent:
        raise ValueError("Extraction intent does not match exact attempt and source.")
    published = {}
    for member in archive.members:
        identity, data = _read_regular(folder / member.name, member.byte_count)
        if data != member.data or _digest(data) != member.sha256:
            raise ValueError("Published extraction member content changed.")
        published[member.name] = identity
    receipt_id, receipt = _read_regular(folder / _RECEIPT, _METADATA_LIMIT)
    if receipt != _receipt(owner, archive, intent, published):
        raise ValueError("Extraction receipt does not match exact member identities.")
    check_folder()
    if (_read_regular(folder / _INTENT, len(intent), intent_id)[1] != intent
            or _read_regular(folder / _RECEIPT, len(receipt), receipt_id)[1] != receipt):
        raise ValueError("Extraction metadata changed during inspection.")
    for member in archive.members:
        if _read_regular(folder / member.name, member.byte_count,
                         published[member.name])[1] != member.data:
            raise ValueError("Extraction member changed during inspection.")
    check_folder()
    return _stop_reason(intent, intent_id, receipt, receipt_id)


def inspect_extraction(gate, owner, payload, *, finalizer=None, development_mode=False):
    """Inspect one historical attempt using the exact immutable fixture oracle.

    A positive result is historical integrity evidence, not permission to
    release capacity or use the output. Earlier unsealed attempts cannot be
    promoted. Missing, incomplete or conflicting artifacts require review.
    """
    if development_mode is not True:
        raise PermissionError("Explicit development-only extraction inspection required.")
    if type(gate) is not CooperativeWorkerGate:
        raise ValueError("Exact cooperative worker gate required.")
    folder = _folder(gate, owner)
    archive = review_zip_fixture(payload, development_mode=True)
    with gate.hold() as session:
        return _inspect_held(gate, session, owner, payload, archive, folder, finalizer)


def _inspect_held(gate, session, owner, payload, archive, folder, finalizer, *, read_source=_read_source):
    evidence, start, stop = _history(session, owner)
    outcome = stop.record.outcome if stop is not None else None
    try:
        source = None
        if finalizer is not None:
            source, actual = read_source(session, finalizer)
            if actual != payload:
                raise ValueError("Finalized source differs from extraction oracle.")
        if start.reason != _start_reason(archive, source):
            raise ValueError("Unbound historical attempt or archive source mismatch.")
        if stop is None or outcome != "completed":
            raise ValueError("No durable completed extraction outcome.")
        if not os.path.lexists(folder):
            raise ValueError("Exact extraction directory is missing.")
        reason = _verified_reason(gate, owner, start, archive, source=source)
        if stop.reason != reason:
            raise ValueError("Durable extraction completion seal mismatch.")
        if finalizer is not None and read_source(session, finalizer) != (source, payload):
            raise ValueError("Finalized source changed during extraction inspection.")
        if _history(session, owner)[0] != evidence:
            raise ValueError("Extraction history changed during inspection.")
    except (OSError, ValueError) as exc:
        return ExtractionInspection(owner, "review_required", folder, outcome, str(exc))
    return ExtractionInspection(owner, "validated_complete", folder, outcome,
                                archive_sha256=archive.archive_sha256,
                                member_count=len(archive.members),
                                byte_count=archive.expanded_bytes)


def inspect_native_extraction(gate, owner, handoff, *, development_mode=False):
    """Inspect exact process-issued generated native source and sealed output."""
    from .native_extraction_source import NativeFixtureExtractionHandoff

    if development_mode is not True:
        raise PermissionError("Explicit development-only native extraction inspection required.")
    if type(gate) is not CooperativeWorkerGate or type(handoff) is not NativeFixtureExtractionHandoff:
        raise ValueError("Exact cooperative gate and native source handoff required.")
    with gate.hold() as session:
        return _inspect_native_held(gate, session, owner, handoff)


def _inspect_native_held(gate, session, owner, handoff):
    """Revalidate generated native evidence inside the caller's live exclusion."""
    from .native_extraction_source import NativeFixtureExtractionHandoff

    if type(handoff) is not NativeFixtureExtractionHandoff or session._gate is not gate:
        raise ValueError("Exact native source and live cooperative gate required.")
    session._check()
    folder = _folder(gate, owner)
    if owner.job_id != handoff.demand.job_id or handoff._journal is not gate._journal:
        raise ValueError("Native source belongs to a different extraction attempt or journal.")
    archive = review_zip_fixture(handoff._oracle, development_mode=True)
    def read_source(held, value):
        held._check()
        return value.read_for_gate(gate)
    return _inspect_held(gate, session, owner, handoff._oracle, archive, folder,
                         handoff, read_source=read_source)


class _DualInspectionSession:
    """Both exact engine locks; no job ownership or mutation capability."""

    def __init__(self, gate, download, extract):
        self._gate, self._download, self._extract = gate, download, extract

    def _check(self):
        if (self._download.verify() != "download"
                or self._extract.verify() != "extract"):
            raise ValueError("Exact dual inspection lifetimes required.")


def inspect_dual_extraction(gate, owner, payload, *, finalizer=None, development_mode=False):
    """Conservative historical inspection of standalone or linked dual ZIP fixtures.

    Both lifetime exclusions are acquired before inspecting any artifact.
    This deliberately refuses even a disjoint active cooperating writer.
    The short admission validation does not span file reads. Exact complete
    histories must remain unchanged; inspection neither proves quiescence
    of noncooperating processes nor authorizes release or repair.
    """
    from .dual_engine_lifetime_gate import DualEngineLifetimeGate

    if development_mode is not True:
        raise PermissionError("Explicit development-only extraction inspection required.")
    if type(gate) is not DualEngineLifetimeGate:
        raise ValueError("Exact dual engine lifetime gate required.")
    if finalizer is not None and (type(finalizer) is not DualSyntheticFinalizer
                                  or finalizer._gate is not gate):
        raise ValueError("Exact linked dual finalizer required.")
    folder = _folder(gate, owner)
    archive = review_zip_fixture(payload, development_mode=True)
    with gate.hold_engine("download") as download, gate.hold_engine("extract") as extract:
        with gate.admission(extract):
            pass
        session = _DualInspectionSession(gate, download, extract)
        def read_source(held_session, value):
            held_session._check()
            return _read_dual_source(gate, (download, extract), value)
        return _inspect_held(gate, session, owner, payload, archive, folder, finalizer,
                             read_source=read_source)
