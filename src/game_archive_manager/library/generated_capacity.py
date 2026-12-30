"""Known logical storage model for the disposable browser demo. No OS probe."""
from dataclasses import asdict
from hashlib import sha256

from .drive_identity import VolumeObservation, VolumeSnapshot, reconcile_volumes
from .persistent_storage_reservations import _json
from .storage_reservation import CapacityEvidence, CapacityReading, CapacityScope

_STAGE = "01234567-89ab-4cde-8012-3456789abcde"
_DEST = "11234567-89ab-4cde-8012-3456789abcde"


def generated_storage():
    """Recreate only the fixed demo volumes used by the original queue."""
    volumes = reconcile_volumes((), VolumeSnapshot((
        VolumeObservation(_STAGE, ("D:\\",)), VolumeObservation(_DEST, ("E:\\",))), True))
    evidence = (CapacityEvidence(CapacityScope(_STAGE, "D:\\"), CapacityReading(10000, 10000), None),
                CapacityEvidence(CapacityScope(_DEST, "E:\\"), CapacityReading(10000, 10000), None))
    return volumes, evidence


def profile_digest(view, evidence):
    """Bind the reviewed logical volume snapshot and positive demand scopes."""
    value = {"snapshot": asdict(view.snapshot), "observations": [asdict(e) for e in evidence]}
    return sha256(_json(value).encode("utf-8")).hexdigest()


class _GeneratedCapacity:
    def __init__(self, evidence):
        self._by_root = {e.scope.root: e for e in evidence}

    def root_volume_id(self, root):
        return self._by_root[root].scope.volume_id

    def capacity(self, root):
        evidence = self._by_root[root]
        if evidence.reading is None or evidence.reason is not None:
            raise OSError("Generated capacity unavailable.")
        return evidence.reading
