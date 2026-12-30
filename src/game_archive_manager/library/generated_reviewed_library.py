"""Durable reviewed copies of generated title sandboxes, never production writes."""
import json
import re
import os
from pathlib import Path

from ..core.runtime_run import RuntimeFixtureRun
from ..core.runtime_owned_directory import RuntimeOwnedDirectory
from .generated_library_placement import GeneratedLibraryPlacement, _NAME
from .generated_title_storage import GeneratedTitleStorage
from .grid_adapter import LibraryGridAdapter
from .pre_import_backup import PreImportBackup
from .persistent_drive_registry import _ordinary_path

_DEV = {"development_mode": True, "confirmed": True}
_PREFIX = "gam-owner-library-receipt-"
_RECEIPT = "reviewed-library.json"


def save_reviewed_library(storage, *, confirmed=False):
    """Make a distinct immutable generated-library snapshot and its receipt.

    The current original and the editable sandbox remain unchanged. A new
    validated copy is selected only after all bytes and receipt are durable.
    """
    if confirmed is not True or type(storage) is not GeneratedTitleStorage:
        raise PermissionError("Explicit reviewed generated title-copy authorization required.")
    source = storage.checked_target(storage.snapshot, storage.backups)
    original = storage.placement
    with original.admission("import", confirmed=True):
        placement = GeneratedLibraryPlacement(original.run, resource_gate=original.resource_gate, **_DEV)
        output, identity = placement.owned.create_file(_NAME)
        before = storage._fingerprint(source, storage._snapshot_id, "edited snapshot",
                                     lambda: storage.checked_target(storage.snapshot, storage.backups))
        storage._copy(source, output)
        if before != storage._fingerprint(source, storage._snapshot_id, "edited snapshot",
                                          lambda: storage.checked_target(storage.snapshot, storage.backups)):
            raise ValueError("Source snapshot changed during copy.")
        PreImportBackup._validate(output)
        LibraryGridAdapter(output).load()
        with output.open("rb+") as stream:
            os.fsync(stream.fileno())
        placement._file_id = identity
        placement._digest = placement._fingerprint(identity)
        placement._sample_kind = "saved_copy"
        placement.require_library()
        return placement, publish_reviewed_placement(placement)


def save_imported_library(scope, *, confirmed=False):
    """Publish only an independently sealed, successfully completed import result."""
    from .generated_import_execution import GeneratedImportExecution, _TARGET
    from .generated_import_recovery import EMPTY, _decode, logical_digest
    from .generated_import_review import _read_exact
    if confirmed is not True or type(scope) is not GeneratedImportExecution:
        raise PermissionError("Explicit reviewed generated import publication required.")
    if not scope._operation_lock.acquire(blocking=False):
        raise ValueError("Import is still active.")
    try:
        if (not scope._attempted or scope._closed or scope.recovery_receipt is None
                or scope.retained_directory is not None):
            raise ValueError("Only an exact completed generated import may be saved.")
        original = scope.review.placement
        with original.admission("import", confirmed=True), scope.recovery_receipt.cleanup_lease():
            scope._check_pristine()
            seal = scope.recovery_receipt.records["complete"]
            if seal == EMPTY:
                raise ValueError("Import has no durable completed receipt.")
            completed = _decode(seal)
            source = scope.owned.checked_file(_TARGET, scope._target_id)
            identity, digest = scope._files[_TARGET]
            if (identity != scope._target_id or digest != completed["target_sha256"]
                    or _read_exact(source, identity)[2] != digest
                    or logical_digest(source) != completed["logical_after"]):
                raise ValueError("Import target differs from the sealed completion.")
            placement = GeneratedLibraryPlacement(original.run, resource_gate=original.resource_gate, **_DEV)
            target, file_id = placement.owned.create_file(_NAME)
            GeneratedTitleStorage._copy(source, target)
            scope._check_pristine()
            scope.recovery_receipt.check()
            if logical_digest(target) != completed["logical_after"]:
                raise ValueError("Saved import copy differs from the reviewed committed result.")
            PreImportBackup._validate(target)
            LibraryGridAdapter(target).load()
            with target.open("rb+") as stream:
                os.fsync(stream.fileno())
            placement._file_id = file_id
            placement._digest = placement._fingerprint(file_id)
            placement._sample_kind = "saved_copy"
            return placement, publish_reviewed_placement(placement)
    finally:
        scope._operation_lock.release()


def publish_reviewed_placement(placement):
    """Persist a receipt only for an exact sealed generated library."""
    if type(placement) is not GeneratedLibraryPlacement:
        raise ValueError("Exact generated placement required.")
    placement.require_library()
    identity = placement._file_id
    evidence = RuntimeOwnedDirectory.create(placement.run, _PREFIX, **_DEV)
    path, receipt_id = evidence.create_file(_RECEIPT)
    value = {
        "version": 1, "run": placement.run.receipt(),
        "directory": placement.owned.path.name,
        "directory_identity": list(placement.owned.identity),
        "file_identity": list(identity), "sha256": placement._digest,
    }
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    with path.open("r+b") as stream:
        info = os.fstat(stream.fileno())
        if (info.st_dev, info.st_ino) != receipt_id:
            raise ValueError("Receipt identity changed.")
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    evidence.checked_file(_RECEIPT, receipt_id)
    if path.read_bytes() != raw:
        raise ValueError("Receipt readback differs.")
    return path


def reopen_reviewed_library(receipt_path, current_placement, *, confirmed=False):
    """Reopen only an independently selected receipt inside the same runtime."""
    if confirmed is not True or type(current_placement) is not GeneratedLibraryPlacement:
        raise PermissionError("Explicit generated reviewed-library reopen required.")
    runtime = current_placement.run.runtime
    work = runtime.checked_path("work")
    receipt = Path(receipt_path).absolute()
    if (receipt.name != _RECEIPT or receipt.parent.parent.parent != work
            or not receipt.parent.name.startswith(_PREFIX)):
        raise ValueError("Select an exact reviewed-library receipt within this generated runtime.")
    _ordinary_path(receipt)
    info = receipt.lstat()
    if info.st_nlink != 1 or not 0 < info.st_size <= 16384:
        raise ValueError("Bounded original generated library receipt required.")
    raw = receipt.read_bytes()
    if receipt.read_bytes() != raw or receipt.lstat().st_ino != info.st_ino:
        raise ValueError("Generated receipt changed while reading.")
    value = json.loads(raw)
    if (type(value) is not dict or set(value) != {"version", "run", "directory", "directory_identity",
                                                 "file_identity", "sha256"} or value["version"] != 1):
        raise ValueError("Invalid generated library receipt.")
    run = RuntimeFixtureRun.reopen(value["run"], development_mode=True)
    if run.runtime.root != runtime.root or run.runtime.runtime_id != runtime.runtime_id or receipt.parent.parent != run.directory:
        raise ValueError("Receipt belongs to another generated runtime or run.")
    run.require_directory(receipt.parent, _PREFIX)
    gate = run.require_workload_gate(current_placement.resource_gate)
    name = value["directory"]
    if type(name) is not str or Path(name).name != name or not name.startswith("gam-library-workspace-"):
        raise ValueError("Invalid reviewed-library directory.")
    identities = []
    for key in ("directory_identity", "file_identity"):
        ids = value[key]
        if type(ids) is not list or len(ids) != 2 or any(type(i) is not int or i < 0 for i in ids) or not ids[1]:
            raise ValueError("Invalid reviewed-library identity.")
        identities.append(tuple(ids))
    owned = RuntimeOwnedDirectory(run, run.directory / name, "gam-library-workspace-", identities[0])
    owned.checked_directory()
    result = GeneratedLibraryPlacement.__new__(GeneratedLibraryPlacement)
    result.run, result._resource_gate, result.owned = run, gate, owned
    result.path = owned.file_path(_NAME)
    result._file_id, result._digest, result._sample_kind = identities[1], value["sha256"], "saved_copy"
    with result.admission("indexing", confirmed=True):
        target = result.require_library()
        PreImportBackup._validate(target)
        LibraryGridAdapter(target).load()
    return result


# Append-only, runtime-scoped active-library selections. No mutable pointer,
# no guessed latest mtime, no scan of archives or arbitrary user directories.
_ACTIVE_RE = re.compile(r"gam-owner-active-library-([0-9]{12})[.]json\Z")


def _active_markers(runtime):
    logs = runtime.checked_path("logs")
    markers = sorted(p for p in logs.iterdir() if _ACTIVE_RE.fullmatch(p.name))
    if len(markers) > 4096:
        raise ValueError("Generated active-library history exceeds its bound.")
    return logs, markers


def _receipt_bytes(path):
    from .generated_import_review import _read_exact
    raw, identity, digest = _read_exact(path)
    if len(raw) > 16384:
        raise ValueError("Generated receipt exceeds its bound.")
    return raw, identity, digest


def remember_active_library(placement, receipt_path, *, expected_current=None):
    """Persist the explicit current library selection, never a production path."""
    receipt = Path(receipt_path).absolute()
    checked = reopen_reviewed_library(receipt, placement, confirmed=True)
    if checked.path != placement.require_library() or checked._digest != placement._digest:
        raise ValueError("Selected receipt does not identify the displayed library.")
    _, receipt_identity, digest = _receipt_bytes(receipt)
    runtime = placement.run.runtime
    logs, markers = _active_markers(runtime)
    if expected_current is not None:
        actual = reopen_active_library(placement)
        if actual is None:
            raise ValueError("No independently saved current library; refresh before committing.")
        active = actual[0]
        if ((active.path, active._digest) != expected_current
                or _active_markers(runtime)[1] != markers):
            raise ValueError("The active library advanced during review; no stale changes published.")
    serial = int(_ACTIVE_RE.fullmatch(markers[-1].name)[1]) + 1 if markers else 1
    if serial >= 10**12:
        raise ValueError("Active library selection history is full.")
    marker = logs / f"gam-owner-active-library-{serial:012d}.json"
    raw = json.dumps({"version": 1, "runtime_id": runtime.runtime_id,
                      "receipt": str(receipt), "receipt_identity": list(receipt_identity),
                      "receipt_sha256": digest}, sort_keys=True, separators=(",", ":")).encode("utf-8")
    # Exclusive create: a concurrent selection cannot overwrite this one.
    with marker.open("xb") as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(stream.fileno())
    if _receipt_bytes(marker)[0] != raw or runtime.checked_path("logs") != logs:
        raise ValueError("Active library marker changed during save.")
    return marker


def reopen_active_library(current_placement):
    """Reopen the latest exact selected receipt, failing closed on invalid evidence."""
    runtime = current_placement.run.runtime
    _, markers = _active_markers(runtime)
    if not markers:
        return None
    marker, _, _ = _receipt_bytes(markers[-1])
    value = json.loads(marker)
    if (type(value) is not dict or set(value) != {"version", "runtime_id", "receipt", "receipt_identity", "receipt_sha256"}
            or value["version"] != 1 or value["runtime_id"] != runtime.runtime_id
            or type(value["receipt"]) is not str):
        raise ValueError("Invalid saved active library selection.")
    receipt = Path(value["receipt"])
    work = runtime.checked_path("work")
    if receipt.name != _RECEIPT or receipt.parent.parent.parent != work:
        raise ValueError("Active library receipt is not in the reviewed generated runtime.")
    _, ident, digest = _receipt_bytes(receipt)
    if list(ident) != value["receipt_identity"] or digest != value["receipt_sha256"]:
        raise ValueError("Active library receipt changed.")
    placement = reopen_reviewed_library(receipt, current_placement, confirmed=True)
    if _receipt_bytes(receipt)[1:] != (ident, digest):
        raise ValueError("Active library receipt changed while reopening.")
    return placement, receipt
