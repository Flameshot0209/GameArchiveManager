"""Mockable archive path evidence, not a file-verification or discovery service.

This bounded layer accepts explicitly authorized exact paths and an injected
metadata provider. It performs no native filesystem operations itself. The
provider contract requires no-follow component metadata and actual volume GUIDs
(not drive letters or inferred serials). A future native provider must implement
that contract and be independently validated before any real archive access.
Repeated samples detect some races, not all; evidence is not a durable lock,
cryptographic verification, or permission to perform a later file operation.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from .drive_identity import (
    ArchiveLocation, DriveRegistryView, normalize_drive_root,
    normalize_relative_path, normalize_volume_id,
)


@dataclass(frozen=True)
class PathMetadata:
    """One no-follow observation of an exact path component.

    File identity is an opaque provider-issued identifier scoped to a volume.
    Size and modification token are metadata, not integrity evidence.
    """
    volume_id: str
    file_id: str
    kind: str
    reparse_point: bool
    size_bytes: int | None = None
    modified_token: str | None = None

    def __post_init__(self):
        object.__setattr__(self, "volume_id", normalize_volume_id(self.volume_id))
        if not isinstance(self.file_id, str) or not self.file_id.strip():
            raise ValueError("Actual component identity is required.")
        if self.kind not in ("directory", "file", "other"):
            raise ValueError("Unrecognized component kind.")
        if type(self.reparse_point) is not bool:
            raise ValueError("Explicit no-follow reparse evidence is required.")
        if self.kind == "file":
            if type(self.size_bytes) is not int or self.size_bytes < 0:
                raise ValueError("Nonnegative observed file size is required.")
            if not isinstance(self.modified_token, str) or not self.modified_token:
                raise ValueError("Observed file modification token is required.")
        elif self.size_bytes is not None or self.modified_token is not None:
            raise ValueError("File metadata is not valid for a non-file component.")


class PathMetadataProvider(Protocol):
    def root_volume_id(self, root: str) -> str:
        """Read the current root's actual Windows volume GUID."""
        ...

    def inspect_component(self, path: str) -> PathMetadata:
        """Obtain no-follow metadata; never follow a link to identify it.

        A native implementation must guard ancestor traversal as well as the
        final component, refuse ambiguous access, and report failures.
        """
        ...


def _canonical_path(path):
    if not isinstance(path, str) or len(path) < 4:
        raise ValueError("Expected an exact absolute drive-letter file path.")
    return normalize_drive_root(path[:3]) + normalize_relative_path(path[3:])


@dataclass(frozen=True)
class ExactPathAuthorization:
    """Explicit caller scope, not inferred from a directory or filename."""
    paths: tuple[str, ...]

    def __post_init__(self):
        if not isinstance(self.paths, tuple) or not self.paths:
            raise ValueError("Explicit authorized file paths are required.")
        paths = tuple(_canonical_path(path) for path in self.paths)
        # Preserve case: Windows may have case-sensitive directories.
        if len(paths) != len(set(paths)):
            raise ValueError("Duplicate authorized file path.")
        object.__setattr__(self, "paths", paths)


@dataclass(frozen=True)
class LocatedArchiveEvidence:
    """Transient metadata of a located ordinary file, not hash verification."""
    location: ArchiveLocation
    observed_path: str
    file_id: str
    size_bytes: int
    modified_token: str

    @property
    def physical_identity_candidate(self) -> tuple[str, str]:
        """Candidate for later identity review, never proof of shared storage."""
        return self.location.volume_id, self.file_id


def _component_paths(path):
    root = path[:3]
    yield root
    if path == root:return
    parts = path[3:].split("\\")
    for index in range(1, len(parts) + 1):
        yield root + "\\".join(parts[:index])


def _sample(provider, path, expected_volume):
    root = path[:3]
    if normalize_volume_id(provider.root_volume_id(root)) != expected_volume:
        raise ValueError("Drive root no longer matches the expected volume.")
    components = tuple(_component_paths(path))
    result = []
    for i, component in enumerate(components):
        meta = provider.inspect_component(component)
        if type(meta) is not PathMetadata:
            raise ValueError("Provider did not supply exact no-follow component metadata.")
        if meta.reparse_point:
            raise ValueError("Reparse points and mounted folders are unsupported.")
        if meta.volume_id != expected_volume:
            raise ValueError("Path component belongs to a different volume.")
        expected_kind = "file" if i == len(components) - 1 else "directory"
        if meta.kind != expected_kind:
            raise ValueError("Archive path must contain ordinary directories and an ordinary file.")
        result.append(meta)
    if normalize_volume_id(provider.root_volume_id(root)) != expected_volume:
        raise ValueError("Drive root changed during inspection.")
    return tuple(result)


def validate_archive_path(
    view: DriveRegistryView,
    path: str,
    *,
    expected_location: ArchiveLocation,
    authorization: ExactPathAuthorization,
    provider: PathMetadataProvider,
) -> LocatedArchiveEvidence:
    """Validate one candidate, fail closed on incomplete or conflicting evidence.

    Authorization is checked before provider access. Missing or inaccessible
    files propagate provider errors, never overwrite verification history or
    imply that the volume is offline. No hashes or file contents are read here.
    """
    path = _canonical_path(path)
    if type(authorization) is not ExactPathAuthorization or path not in authorization.paths:
        raise PermissionError("Path is outside the explicit authorized file scope.")
    if type(view) is not DriveRegistryView or type(expected_location) is not ArchiveLocation:
        raise ValueError("Exact current volume view and expected location are required.")
    if view.locate_path(path) != expected_location:
        raise ValueError("Candidate path does not match the expected archive location.")
    if path not in view.resolve_candidates(expected_location):
        raise ValueError("Candidate is not present in the complete current volume view.")
    first = _sample(provider, path, expected_location.volume_id)
    second = _sample(provider, path, expected_location.volume_id)
    if first != second:
        raise ValueError("Path identity or file metadata changed during inspection.")
    file = second[-1]
    return LocatedArchiveEvidence(expected_location, path, file.file_id,
                                  file.size_bytes, file.modified_token)
