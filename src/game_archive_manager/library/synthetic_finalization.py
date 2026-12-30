"""Verified, no-clobber publication of a completed synthetic transfer.

Only fixed filenames inside the existing disposable transfer fixture are used.
The source partial is preserved. A new output copy consumes the reserved output
budget. A flushed stage is published with an exclusive same-directory hard link;
only its verified staging name is removed. Unsupported filesystems fail closed.
Intent, output and receipt are separate crash domains. Incomplete publication
is retained for review, never adopted, overwritten or automatically repaired.
No production paths, native capacity verification or automatic claim release.
"""
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
import stat

from .persistent_drive_registry import _ordinary_path
from .persistent_storage_reservations import _file_id, _json
from .transfer_checkpoints import PersistentTransferCheckpoints, _identity

_INTENT = "finalization.intent.json"
_STAGE = "finalization.output.stage"
_OUTPUT = "archive.fixture"
_RECEIPT_STAGE = "finalization.receipt.stage"
_RECEIPT = "finalization.receipt.json"
_METADATA_LIMIT = 65536


@dataclass(frozen=True)
class FinalizationPreview:
    checkpoint_history: tuple
    job_history: tuple
    reservation_history: tuple
    intent: bytes
    target_path: Path
    byte_count: int
    sha256: str


@dataclass(frozen=True)
class FinalizationInspection:
    status: str
    target_path: Path
    byte_count: int | None = None
    sha256: str | None = None
    reason: str | None = None


def _stat_identity(info, links=1):
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != links or not info.st_ino:
        raise ValueError("Exact ordinary fixture file and link count required.")
    return info.st_dev, info.st_ino


def _read_regular(path, limit, expected=None):
    identity = _file_id(path)
    if expected is not None and identity != expected:
        raise ValueError("Fixture file identity changed.")
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if _stat_identity(before) != identity or before.st_size > limit:
            raise ValueError("Unexpected fixture file identity or size.")
        data = stream.read(limit + 1)
        after = os.fstat(stream.fileno())
        if (_stat_identity(after) != identity or len(data) != before.st_size
                or after.st_size != before.st_size or len(data) > limit):
            raise ValueError("Fixture file changed during bounded read.")
    if _file_id(path) != identity or path.stat().st_size != len(data):
        raise ValueError("Fixture file changed after bounded read.")
    return identity, data


def _write_exclusive(path, data):
    with path.open("xb", buffering=0) as stream:
        identity = _stat_identity(os.fstat(stream.fileno()))
        if stream.write(data) != len(data):
            raise OSError("Short synthetic finalization write.")
        os.fsync(stream.fileno())
    if _read_regular(path, len(data), identity)[1] != data:
        raise ValueError("Flushed staging bytes do not match expected content.")
    return identity


def _publish(stage, target, identity):
    """No-replace publication; leave ambiguous artifacts on any failure."""
    if _file_id(stage) != identity:
        raise ValueError("Staged fixture identity changed.")
    os.link(stage, target)  # existing file, directory or link is never replaced
    for path in (stage, target):
        if _stat_identity(_ordinary_path(path).stat(), links=2) != identity:
            raise ValueError("Published fixture links do not match reviewed stage.")
    # Remove only this operation's verified staging name, never the partial.
    stage.unlink()
    if _file_id(target) != identity:
        raise ValueError("Published fixture identity changed.")


class SyntheticFinalizer:
    def __init__(self, checkpoints, *, development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit development-only finalization opt-in required.")
        if type(checkpoints) is not PersistentTransferCheckpoints:
            raise ValueError("Exact synthetic checkpoint service required.")
        self._book = checkpoints
        self._gate = checkpoints._gate
        self._issued = None

    @property
    def target_path(self):
        return self._path(_OUTPUT)

    def _path(self, name):
        return self._book.partial_path.parent / name

    def _artifacts(self):
        return tuple(name for name in (_INTENT, _STAGE, _OUTPUT, _RECEIPT_STAGE, _RECEIPT)
                     if os.path.lexists(self._path(name)))

    def _evidence(self, session, *, require_claim):
        session._check()
        book = self._book
        book._check()
        history = book.history()
        inspection = book._inspect_held(session)
        if (inspection.status != "validated_complete" or not history
                or inspection.checkpoint != history[-1]
                or inspection.observed_bytes != book.store.source_size):
            raise ValueError("Exact validated complete checkpoint required.")
        last = history[-1]
        owner = last.ownership
        jobs = self._gate._journal.history()
        stops = [e for e in jobs if e.action == "stop"
                 and e.record.attempt_id == owner.attempt_id]
        current = next((j for j in self._gate._journal.jobs
                        if j.demand.job_id == owner.job_id), None)
        if (len(stops) != 1 or current is None or current.kind != "download"
                or current.state not in ("stopped", "finished") or current.outcome != "completed"
                or current.attempt_id != owner.attempt_id
                or current.reservation_id != owner.reservation_id
                or stops[0].record.outcome != "completed"
                or stops[0].record.demand != current.demand
                or stops[0].record.reservation_id != owner.reservation_id):
            raise ValueError("Exact recorded completed download attempt required.")
        budget = current.demand.output
        if budget.bytes_required is None or budget.bytes_required < book.store.source_size:
            raise ValueError("Final copy exceeds reserved output byte budget.")
        ledger = self._gate._reservations.history()
        if require_claim and (current.state != "stopped"
                or any(j.state == "started" for j in self._gate._journal.jobs)
                or not any(c.reservation_id == owner.reservation_id and c.demand == current.demand
                           for c in self._gate._reservations.outstanding)):
            raise ValueError("Exact outstanding completed claim and no unresolved writers required.")
        _, data = _read_regular(book.partial_path, book.store.source_size, last.output_identity)
        digest = sha256(data).hexdigest()
        if data != book._source or digest != book.store.source_digest:
            raise ValueError("Completed transfer content or SHA-256 mismatch.")
        intent = _json({
            "version": 1, "checkpoint_store": _identity(book.store),
            "checkpoint_revision": last.revision, "stop_revision": stops[0].revision,
            "job_id": owner.job_id, "attempt_id": owner.attempt_id,
            "reservation_id": owner.reservation_id, "partial_identity": last.output_identity,
            "output_volume_id": budget.volume_id, "output": _OUTPUT,
            "byte_count": len(data), "sha256": digest,
        }).encode("utf-8")
        if len(intent) > _METADATA_LIMIT:
            raise ValueError("Finalization metadata exceeds fixture limit.")
        return FinalizationPreview(history, jobs, ledger, intent, self.target_path,
                                   len(data), digest), data

    def _preview_held(self, session):
        self._book._check()
        if self._artifacts():
            raise FileExistsError("Existing finalization artifacts require review; no overwrite.")
        return self._evidence(session, require_claim=True)[0]

    def preview(self):
        self._issued = None
        with self._gate.hold() as session:
            plan = self._preview_held(session)
        self._issued = plan
        return plan

    @staticmethod
    def _receipt(plan, identity):
        return _json({"version": 1, "intent_sha256": sha256(plan.intent).hexdigest(),
                      "output_identity": identity, "output": _OUTPUT,
                      "byte_count": plan.byte_count, "sha256": plan.sha256}).encode("utf-8")

    def _inspect_held(self, session):
        self._book._check()
        artifacts = self._artifacts()
        if not artifacts:
            return FinalizationInspection("not_finalized", self.target_path)
        if set(artifacts) != {_INTENT, _OUTPUT, _RECEIPT}:
            return FinalizationInspection("review_required", self.target_path,
                                          reason="Incomplete or conflicting finalization artifacts.")
        try:
            plan, source = self._evidence(session, require_claim=False)
            if _read_regular(self._path(_INTENT), _METADATA_LIMIT)[1] != plan.intent:
                raise ValueError("Finalization intent does not match completed transfer.")
            identity, data = _read_regular(self.target_path, plan.byte_count)
            if data != source or sha256(data).hexdigest() != plan.sha256:
                raise ValueError("Published output content or SHA-256 mismatch.")
            if _read_regular(self._path(_RECEIPT), _METADATA_LIMIT)[1] != self._receipt(plan, identity):
                raise ValueError("Finalization receipt does not match published file identity.")
            self._book._check()
            if _file_id(self.target_path) != identity:
                raise ValueError("Published file identity changed.")
        except (OSError, ValueError) as exc:
            return FinalizationInspection("review_required", self.target_path, reason=str(exc))
        return FinalizationInspection("validated_final", self.target_path,
                                      plan.byte_count, plan.sha256)

    def inspect(self):
        """Observe exact receipt and bytes; not permission to release a claim."""
        with self._gate.hold() as session:
            return self._inspect_held(session)

    def confirm(self, plan, *, confirmed=False):
        if confirmed is not True:
            raise PermissionError("Explicit finalization confirmation required.")
        if type(plan) is not FinalizationPreview or plan is not self._issued:
            raise ValueError("Exact current issued finalization preview required.")
        self._issued = None
        with self._gate.hold() as session:
            if self._preview_held(session) != plan:
                raise ValueError("Finalization evidence changed; review again.")
            fresh, data = self._evidence(session, require_claim=True)
            if fresh != plan:
                raise ValueError("Finalization evidence changed; review again.")
            _write_exclusive(self._path(_INTENT), plan.intent)
            self._book._check()
            identity = _write_exclusive(self._path(_STAGE), data)
            if self._evidence(session, require_claim=True)[0] != plan:
                raise ValueError("Finalization evidence changed before publication.")
            _publish(self._path(_STAGE), self.target_path, identity)
            if _read_regular(self.target_path, plan.byte_count, identity)[1] != data:
                raise ValueError("Published output differs from verified transfer.")
            if (self._evidence(session, require_claim=True)[0] != plan
                    or _read_regular(self._path(_INTENT), _METADATA_LIMIT)[1] != plan.intent):
                raise ValueError("Finalization evidence changed before receipt.")
            receipt = self._receipt(plan, identity)
            rid = _write_exclusive(self._path(_RECEIPT_STAGE), receipt)
            self._book._check()
            _publish(self._path(_RECEIPT_STAGE), self._path(_RECEIPT), rid)
            result = self._inspect_held(session)
            if result.status != "validated_final":
                raise ValueError("Published synthetic fixture requires review.")
            return result
