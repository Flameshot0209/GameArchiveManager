"""Bounded, read-only archive discovery over an injected inventory provider.

No native directory scanner, file contents, hashing, library writes or automatic
activation. Directory listings must be no-follow observations supplied by a
trusted provider; a future native implementation must enforce that contract.
Inventory evidence is transient and is not a verified archive association.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Iterable, Protocol

from .archive_path_evidence import (
    ExactPathAuthorization, LocatedArchiveEvidence, PathMetadata,
    PathMetadataProvider, _canonical_path, _component_paths, validate_archive_path,
)
from .drive_identity import ArchiveLocation, DriveRegistryView, normalize_relative_path, normalize_volume_id


class InventoryProvider(PathMetadataProvider, Protocol):
    def children(self, directory: str) -> Iterable[str]:
        """Yield immediate child names only, without following reparse points."""
        ...


@dataclass(frozen=True)
class InventoryScope:
    directory: str
    volume_id: str
    extensions: tuple[str, ...]
    max_entries: int = 10000
    max_depth: int = 16
    max_candidates: int = 2000

    def __post_init__(self):
        # Deliberately reject whole-volume roots, UNC and ambiguous paths.
        object.__setattr__(self, "directory", _canonical_path(self.directory))
        object.__setattr__(self, "volume_id", normalize_volume_id(self.volume_id))
        if not isinstance(self.extensions, tuple) or not self.extensions:
            raise ValueError("Explicit archive extensions are required.")
        if any(not isinstance(e, str) or not re.fullmatch(r"\.[A-Za-z0-9]{1,12}", e)
               for e in self.extensions):
            raise ValueError("Extensions must be simple dot-prefixed suffixes.")
        ext = tuple(e.lower() for e in self.extensions)
        if len(set(ext)) != len(ext):
            raise ValueError("Duplicate archive extension.")
        object.__setattr__(self, "extensions", tuple(sorted(ext)))
        for value, upper in ((self.max_entries, 1000000), (self.max_depth, 64),
                             (self.max_candidates, 100000)):
            if type(value) is not int or not 1 <= value <= upper:
                raise ValueError("Invalid explicit inventory limit.")


@dataclass(frozen=True)
class InventoryIssue:
    path: str
    reason: str


@dataclass(frozen=True)
class ArchiveInventory:
    scope: InventoryScope
    candidates: tuple[LocatedArchiveEvidence, ...]
    issues: tuple[InventoryIssue, ...]
    entries_seen: int
    complete: bool

    @property
    def reviewable(self):
        """Incomplete evidence can be displayed but not used for linking."""
        return self.complete and not self.issues


def _directory_sample(provider, path, volume):
    if normalize_volume_id(provider.root_volume_id(path[:3])) != volume:
        raise ValueError("Drive root no longer matches inventory volume.")
    rows = []
    for component in _component_paths(path):
        meta = provider.inspect_component(component)
        if (type(meta) is not PathMetadata or meta.volume_id != volume
                or meta.reparse_point or meta.kind != "directory"):
            raise ValueError("Inventory directory is redirected, ambiguous or not ordinary.")
        rows.append(meta)
    if normalize_volume_id(provider.root_volume_id(path[:3])) != volume:
        raise ValueError("Drive root changed during directory inspection.")
    return tuple(rows)


def inventory_archives(view: DriveRegistryView, scope: InventoryScope, *,
                       provider: InventoryProvider, authorized=False, cancelled=None) -> ArchiveInventory:
    """Inspect one explicitly approved directory with strict work limits.

    A malformed name, inaccessible entry, changed identity, duplicate listing,
    repeated directory identity or exhausted budget stops the inventory.
    Known unsupported ordinary files are ignored; links are never traversed.
    Partial candidates remain diagnostic only, not reviewable link evidence.
    """
    if authorized is not True:
        raise PermissionError("Explicit inventory authorization required.")
    if type(view) is not DriveRegistryView or type(scope) is not InventoryScope:
        raise ValueError("Exact volume view and inventory scope required.")
    location = ArchiveLocation(scope.volume_id, scope.directory[3:])
    if (view.locate_path(scope.directory) != location
            or scope.directory not in view.resolve_candidates(location)):
        raise ValueError("Inventory directory does not match current volume evidence.")

    candidates = []
    issues = []
    seen_directories = set()
    entries = 0
    current = scope.directory

    def walk(directory, depth):
        nonlocal entries, current
        current = directory
        if cancelled is not None and cancelled():
            raise ValueError("Inventory cancelled; partial metadata only.")
        before = _directory_sample(provider, directory, scope.volume_id)
        identity = before[-1].file_id
        if identity in seen_directories:
            raise ValueError("Repeated directory identity; refusing ambiguous traversal.")
        seen_directories.add(identity)
        names = set()
        iterator = iter(provider.children(directory))
        try:
            for name in iterator:
                current = directory
                if cancelled is not None and cancelled():
                    raise ValueError("Inventory cancelled; partial metadata only.")
                if entries >= scope.max_entries:
                    raise ValueError("Inventory entry limit reached.")
                entries += 1
                if (not isinstance(name, str) or "\\" in name
                        or normalize_relative_path(name) != name):
                    raise ValueError("Provider returned an unsafe child name.")
                if name in names:
                    raise ValueError("Provider returned a duplicate child name.")
                names.add(name)
                child = directory + "\\" + name
                current = child
                # Recheck the parent before any child inspection.
                if _directory_sample(provider, directory, scope.volume_id) != before:
                    raise ValueError("Inventory directory identity changed.")
                meta = provider.inspect_component(child)
                if type(meta) is not PathMetadata or meta.volume_id != scope.volume_id:
                    raise ValueError("Child metadata is invalid or crosses a volume.")
                if meta.reparse_point:
                    raise ValueError("Reparse point encountered; inventory stopped.")
                if meta.kind == "directory":
                    if depth >= scope.max_depth:
                        raise ValueError("Inventory depth limit reached.")
                    walk(child, depth + 1)
                elif meta.kind == "file":
                    suffix = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
                    if suffix in scope.extensions:
                        if len(candidates) >= scope.max_candidates:
                            raise ValueError("Inventory candidate limit reached.")
                        evidence = validate_archive_path(
                            view, child, expected_location=ArchiveLocation(scope.volume_id, child[3:]),
                            authorization=ExactPathAuthorization((child,)), provider=provider,
                        )
                        if (evidence.file_id, evidence.size_bytes, evidence.modified_token) != (
                                meta.file_id, meta.size_bytes, meta.modified_token):
                            raise ValueError("Candidate changed since initial observation.")
                        candidates.append(evidence)
                else:
                    raise ValueError("Unsupported child object kind.")
            current = directory
            if _directory_sample(provider, directory, scope.volume_id) != before:
                raise ValueError("Inventory directory identity changed.")
        finally:
            close = getattr(iterator, "close", None)
            if close is not None:
                close()

    try:
        walk(scope.directory, 0)
    except (OSError, ValueError, TypeError) as exc:
        issues.append(InventoryIssue(current, str(exc)))
    return ArchiveInventory(scope, tuple(sorted(candidates, key=lambda e: e.observed_path)),
                            tuple(issues), entries, not issues)
