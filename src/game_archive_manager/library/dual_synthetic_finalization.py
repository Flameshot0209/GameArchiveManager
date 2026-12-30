"""Explicit verified publication of sealed dual-engine synthetic transfers.

Both engine exclusions are required for preview, publication and inspection.
This conservative boundary is not parallel file publication. It preserves the
source partial and current claim; only fixed fixture names are writable.
Publication is not a cross-store transaction. Ambiguous artifacts are retained.
No real sources, native volume authorization, automatic release or repair.
"""
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from hashlib import sha256
import os
from pathlib import Path

from .synthetic_transfer import (
    _dual_transfer_path, _verified_dual_transfer, _dir_id,
)
from .synthetic_finalization import (
    _INTENT, _STAGE, _OUTPUT, _RECEIPT_STAGE, _RECEIPT, _METADATA_LIMIT,
    _read_regular, _write_exclusive, _publish,
)
from .persistent_storage_reservations import _json


@dataclass(frozen=True)
class DualPublicationPreview:
    job_history: tuple
    reservation_history: tuple
    intent: bytes
    target_path: Path
    byte_count: int
    sha256: str


@dataclass(frozen=True)
class DualPublicationInspection:
    status: str
    target_path: Path
    byte_count: int | None = None
    sha256: str | None = None
    reason: str | None = None


class DualSyntheticFinalizer:
    """Publish one explicitly retained and durably sealed synthetic download."""

    def __init__(self, gate, descriptor, owner, payload, *, development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit development-only publication required.")
        self._partial = _dual_transfer_path(gate, descriptor, owner, payload)
        self._gate, self._descriptor, self._owner = gate, descriptor, owner
        self._payload = payload
        self._issued = None

    @property
    def target_path(self):
        return self._path(_OUTPUT)

    def _path(self, name):
        return self._partial.parent / name

    def _folder_check(self):
        if (_dual_transfer_path(self._gate, self._descriptor, self._owner, self._payload)
                != self._partial or _dir_id(self._partial.parent) != self._descriptor.folder_identity):
            raise ValueError("Exact publication fixture folder required.")

    def _artifacts(self):
        self._folder_check()
        return tuple(name for name in (_INTENT, _STAGE, _OUTPUT, _RECEIPT_STAGE, _RECEIPT)
                     if os.path.lexists(self._path(name)))

    @contextmanager
    def _held(self):
        with self._gate.hold_engine("download") as download, self._gate.hold_engine("extract") as extract:
            with self._gate.admission(download):
                pass
            yield download, extract

    def _evidence(self, held, *, require_claim):
        self._folder_check()
        history, start, stop, partial_id, data = _verified_dual_transfer(
            self._gate, *held, self._descriptor, self._owner, self._payload)
        current = next((j for j in self._gate._journal.jobs
                        if j.demand.job_id == self._owner.job_id), None)
        if (current is None or current.kind != "download"
                or current.state not in ("stopped", "finished") or current.outcome != "completed"
                or current.attempt_id != self._owner.attempt_id
                or current.reservation_id != self._owner.reservation_id
                or stop.record.demand != current.demand):
            raise ValueError("Exact durable completed download required.")
        budget = current.demand.output
        if budget.bytes_required is None or budget.bytes_required < len(data):
            raise ValueError("Final copy exceeds reserved output byte budget.")
        if require_claim and (current.state != "stopped"
                or any(j.state == "started" for j in self._gate._journal.jobs)
                or not any(c.reservation_id == self._owner.reservation_id and c.demand == current.demand
                           for c in self._gate._reservations.outstanding)):
            raise ValueError("Exact outstanding completed claim and no unresolved writers required.")
        intent = _json({
            "version": 2, "descriptor": asdict(self._descriptor),
            "ownership": asdict(self._owner), "start_revision": start.revision,
            "stop_revision": stop.revision, "partial_identity": partial_id,
            "output_volume_id": budget.volume_id, "output": _OUTPUT,
            "byte_count": len(data), "sha256": self._descriptor.sha256,
        }).encode("utf-8")
        if len(intent) > _METADATA_LIMIT:
            raise ValueError("Publication metadata exceeds fixture limit.")
        if (self._verified_history(held) != history):
            raise ValueError("Publication evidence changed; review again.")
        return DualPublicationPreview(history[0], history[1], intent,
                                      self.target_path, len(data), self._descriptor.sha256), data

    def _verified_history(self, held):
        return _verified_dual_transfer(
            self._gate, *held, self._descriptor, self._owner, self._payload)[0]

    def _preview_held(self, held):
        if self._artifacts():
            raise FileExistsError("Existing finalization artifacts require review; no overwrite.")
        return self._evidence(held, require_claim=True)[0]

    def preview(self):
        self._issued = None
        with self._held() as held:
            plan = self._preview_held(held)
        self._issued = plan
        return plan

    @staticmethod
    def _receipt(plan, identity):
        return _json({"version": 2, "intent_sha256": sha256(plan.intent).hexdigest(),
                      "output_identity": identity, "output": _OUTPUT,
                      "byte_count": plan.byte_count, "sha256": plan.sha256}).encode("utf-8")

    def _inspect_held(self, held):
        try:
            artifacts = self._artifacts()
            if not artifacts:
                return DualPublicationInspection("not_finalized", self.target_path)
            if set(artifacts) != {_INTENT, _OUTPUT, _RECEIPT}:
                raise ValueError("Incomplete or conflicting finalization artifacts.")
            plan, source = self._evidence(held, require_claim=False)
            iid, intent = _read_regular(self._path(_INTENT), _METADATA_LIMIT)
            identity, data = _read_regular(self.target_path, plan.byte_count)
            rid, receipt = _read_regular(self._path(_RECEIPT), _METADATA_LIMIT)
            if (intent != plan.intent or data != source or receipt != self._receipt(plan, identity)):
                raise ValueError("Publication intent, output or receipt mismatch.")
            if (self._evidence(held, require_claim=False)[0] != plan
                    or _read_regular(self._path(_INTENT), len(intent), iid)[1] != intent
                    or _read_regular(self.target_path, len(data), identity)[1] != data
                    or _read_regular(self._path(_RECEIPT), len(receipt), rid)[1] != receipt
                    or set(self._artifacts()) != {_INTENT, _OUTPUT, _RECEIPT}):
                raise ValueError("Publication evidence changed during inspection.")
        except (OSError, ValueError) as exc:
            return DualPublicationInspection("review_required", self.target_path, reason=str(exc))
        return DualPublicationInspection("validated_final", self.target_path,
                                         plan.byte_count, plan.sha256)

    def inspect(self):
        with self._held() as held:
            return self._inspect_held(held)

    def confirm(self, plan, *, confirmed=False):
        if confirmed is not True:
            raise PermissionError("Explicit publication confirmation required.")
        if type(plan) is not DualPublicationPreview or plan is not self._issued:
            raise ValueError("Exact current issued publication preview required.")
        self._issued = None
        with self._held() as held:
            if self._preview_held(held) != plan:
                raise ValueError("Publication evidence changed; review again.")
            fresh, data = self._evidence(held, require_claim=True)
            if fresh != plan:
                raise ValueError("Publication evidence changed; review again.")

            def recheck():
                if self._evidence(held, require_claim=True)[0] != plan:
                    raise ValueError("Publication evidence changed; review again.")

            _write_exclusive(self._path(_INTENT), plan.intent)
            recheck()
            identity = _write_exclusive(self._path(_STAGE), data)
            recheck()
            _publish(self._path(_STAGE), self.target_path, identity)
            if (_read_regular(self.target_path, plan.byte_count, identity)[1] != data
                    or _read_regular(self._path(_INTENT), _METADATA_LIMIT)[1] != plan.intent):
                raise ValueError("Published bytes or intent changed before receipt.")
            recheck()
            receipt = self._receipt(plan, identity)
            rid = _write_exclusive(self._path(_RECEIPT_STAGE), receipt)
            recheck()
            _publish(self._path(_RECEIPT_STAGE), self._path(_RECEIPT), rid)
            recheck()
            result = self._inspect_held(held)
            if result.status != "validated_final":
                raise ValueError("Published synthetic fixture requires review.")
            return result
