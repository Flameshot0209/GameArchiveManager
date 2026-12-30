"""Pure Windows volume identity and archive-location model.

Consumes explicit, already collected volume GUID/drive-letter observations.
Never enumerates the operating system, probes a path, writes a registry or
changes existing verification evidence. GUID identity is Windows-local evidence,
not a permanent physical disk serial or proof of a particular archive file.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import re
from uuid import UUID

_GUID = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
_ROOT = re.compile(r"[A-Za-z]:\\")
_RESERVED = re.compile(r"(?i)(?:CON|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?")


def normalize_volume_id(value: str) -> str:
    """Normalize a GUID or the Windows volume GUID path to its UUID text."""
    if not isinstance(value, str):
        raise ValueError("A Windows volume GUID is required.")
    if value.lower().startswith("\\\\?\\volume{") and value.endswith("}\\"):
        value = value[11:-2]
    if not _GUID.fullmatch(value):
        raise ValueError("A Windows volume GUID is required; a label or letter is not identity.")
    guid = UUID(value)
    if guid.int == 0:
        raise ValueError("The nil volume GUID is not a usable identity.")
    return str(guid)


def normalize_drive_root(value: str) -> str:
    """Only local drive-letter roots are supported by this first model."""
    if not isinstance(value, str) or not _ROOT.fullmatch(value):
        raise ValueError("Expected a local drive-letter root such as D:\\.")
    return value[0].upper() + ":\\"


def normalize_relative_path(value: str) -> str:
    """Validate a nonempty Windows relative file path without touching disk."""
    if not isinstance(value, str) or not value:
        raise ValueError("A volume-relative file path is required.")
    parts = value.split("\\")
    for part in parts:
        if (not part or part in (".", "..") or part.endswith((" ", "."))
                or any(ord(c) < 32 or c in '<>:"/|?*' for c in part)
                or _RESERVED.fullmatch(part)):
            raise ValueError("Unsafe or unsupported volume-relative path.")
    return "\\".join(parts)


@dataclass(frozen=True)
class VolumeObservation:
    volume_id: str
    drive_roots: tuple[str, ...] = ()
    label: str = ""

    def __post_init__(self):
        object.__setattr__(self, "volume_id", normalize_volume_id(self.volume_id))
        if not isinstance(self.drive_roots, tuple):
            raise ValueError("Drive roots must be an explicit tuple.")
        roots = tuple(normalize_drive_root(root) for root in self.drive_roots)
        if len(set(roots)) != len(roots):
            raise ValueError("Duplicate drive root in volume observation.")
        object.__setattr__(self, "drive_roots", tuple(sorted(roots)))
        if not isinstance(self.label, str):
            raise ValueError("Volume label must be text.")


@dataclass(frozen=True)
class VolumeSnapshot:
    observations: tuple[VolumeObservation, ...]
    complete: bool

    def __post_init__(self):
        if type(self.complete) is not bool:
            raise ValueError("Snapshot completeness must be explicit.")
        if not isinstance(self.observations, tuple) or any(
                type(row) is not VolumeObservation for row in self.observations):
            raise ValueError("Expected explicit volume observations.")
        ids = [row.volume_id for row in self.observations]
        roots = [root for row in self.observations for root in row.drive_roots]
        if len(ids) != len(set(ids)):
            raise ValueError("Conflicting or repeated volume identity.")
        if len(roots) != len(set(roots)):
            raise ValueError("A drive letter is claimed by multiple volumes.")


@dataclass(frozen=True)
class KnownVolume:
    """Last recorded volume evidence; never treated as a current connection."""
    volume_id: str
    last_roots: tuple[str, ...] = ()
    label: str = ""

    def __post_init__(self):
        row = VolumeObservation(self.volume_id, self.last_roots, self.label)
        object.__setattr__(self, "volume_id", row.volume_id)
        object.__setattr__(self, "last_roots", row.drive_roots)


class VolumeState(str, Enum):
    ONLINE = "online"
    NO_DRIVE_LETTER = "observed_without_drive_letter"
    OFFLINE = "not_observed_in_complete_snapshot"
    UNKNOWN = "not_observed_in_incomplete_snapshot"


@dataclass(frozen=True)
class VolumeStatus:
    known: KnownVolume
    state: VolumeState
    current_roots: tuple[str, ...] = ()


@dataclass(frozen=True)
class ArchiveLocation:
    volume_id: str
    relative_path: str

    def __post_init__(self):
        object.__setattr__(self, "volume_id", normalize_volume_id(self.volume_id))
        object.__setattr__(self, "relative_path", normalize_relative_path(self.relative_path))


@dataclass(frozen=True)
class DriveRegistryView:
    """Reconciled in-memory view. Resolution proposes paths, not file status."""
    snapshot: VolumeSnapshot
    statuses: tuple[VolumeStatus, ...]

    @property
    def known_volumes(self) -> tuple[KnownVolume, ...]:
        return tuple(row.known for row in self.statuses)

    def status_for(self, volume_id: str) -> VolumeStatus | None:
        key = normalize_volume_id(volume_id)
        return next((row for row in self.statuses if row.known.volume_id == key), None)

    def locate_path(self, absolute_path: str) -> ArchiveLocation:
        """Associate a drive-letter file path only using current complete evidence."""
        if not self.snapshot.complete:
            raise ValueError("Complete current volume evidence is required for path association.")
        if not isinstance(absolute_path, str) or len(absolute_path) < 4:
            raise ValueError("Expected an absolute drive-letter file path.")
        root = normalize_drive_root(absolute_path[:3])
        relative = normalize_relative_path(absolute_path[3:])
        for observed in self.snapshot.observations:
            if root in observed.drive_roots:
                return ArchiveLocation(observed.volume_id, relative)
        raise ValueError("Drive letter not present in current volume evidence.")

    def resolve_candidates(self, location: ArchiveLocation) -> tuple[str, ...]:
        """Return syntactic current candidates only; never a verified file."""
        if type(location) is not ArchiveLocation:
            raise ValueError("An exact volume-relative archive location is required.")
        if not self.snapshot.complete:
            return ()
        row = self.status_for(location.volume_id)
        if row is None or row.state is not VolumeState.ONLINE:
            return ()
        return tuple(root + location.relative_path for root in row.current_roots)


def reconcile_volumes(known: tuple[KnownVolume, ...], snapshot: VolumeSnapshot) -> DriveRegistryView:
    """Produce a new view without mutating the prior known-volume evidence.

    Absence in an incomplete observation is unknown, not offline. A reused
    letter is never a match. Multiple letters for one GUID remain candidates.
    """
    if type(snapshot) is not VolumeSnapshot:
        raise ValueError("An explicit volume snapshot is required.")
    if not isinstance(known, tuple) or any(type(row) is not KnownVolume for row in known):
        raise ValueError("Expected an explicit tuple of known volumes.")
    previous = {row.volume_id: row for row in known}
    if len(previous) != len(known):
        raise ValueError("Duplicate known volume identity.")
    current = {row.volume_id: row for row in snapshot.observations}
    statuses = []
    for key in sorted(previous.keys() | current.keys()):
        before = previous.get(key)
        seen = current.get(key)
        if seen is None:
            state = VolumeState.OFFLINE if snapshot.complete else VolumeState.UNKNOWN
            statuses.append(VolumeStatus(before, state))
        else:
            # Retain last known nonempty roots for historical display, not resolution.
            last = seen.drive_roots or (before.last_roots if before else ())
            saved = KnownVolume(key, last, seen.label)
            state = VolumeState.ONLINE if seen.drive_roots else VolumeState.NO_DRIVE_LETTER
            statuses.append(VolumeStatus(saved, state, seen.drive_roots))
    return DriveRegistryView(snapshot, tuple(statuses))
