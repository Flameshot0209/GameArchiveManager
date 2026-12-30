"""Read-only discovery and individual verification of generated output evidence.

Directory names and receipt metadata are candidates, never ownership or proof
of completion. No inventory operation opens an orphan database or deletes,
moves, adopts or resumes anything. The explicit verifier reads only the
selected generated output through its existing independently checked receipt.
"""
from dataclasses import dataclass
import json
import os
from pathlib import Path

from ..core.runtime_root import RuntimeRoot
from ..core.runtime_run import RuntimeFixtureRun, _identity as directory_identity
from .generated_import_recovery import (
    RESTORE_PREFIX, RESTORE_RE, RESTORED, _checked_record, _decode, _identity, _name,
    verify_generated_import_backup_copy,
)
from .generated_spreadsheet_export import (
    _PREFIX as EXPORT_PREFIX, _RECEIPT as EXPORT_RE, verify_generated_export,
)

_MAX_ENTRIES = 2048
_MAX_RUNS = 64
_MAX_RECEIPTS = 32
_MAX_FOLDERS = 128
_KINDS = (
    ("backup_copy", RESTORE_PREFIX, RESTORE_RE),
    ("spreadsheet_export", EXPORT_PREFIX, EXPORT_RE),
)


class InventoryLimitError(RuntimeError):
    """The bounded inventory cannot safely report a complete snapshot."""


@dataclass(frozen=True)
class ReceiptCandidate:
    kind: str
    path: Path
    folder: Path | None
    detail: str


@dataclass(frozen=True)
class FolderCandidate:
    kind: str
    path: Path
    status: str
    receipt_candidates: tuple[Path, ...]


@dataclass(frozen=True)
class OutputInventory:
    receipts: tuple[ReceiptCandidate, ...]
    folders: tuple[FolderCandidate, ...]
    unreadable_runs: tuple[Path, ...]


@dataclass(frozen=True)
class VerifiedOutput:
    kind: str
    receipt: Path
    path: Path
    size: int


def _require(runtime, development_mode, confirmed):
    if development_mode is not True or confirmed is not True:
        raise PermissionError("Explicit generated output inventory review required.")
    if type(runtime) is not RuntimeRoot:
        raise ValueError("Exact generated runtime required.")


def _entries(directory, budget):
    """Bound all entries, including unrelated names, not only matched candidates."""
    with os.scandir(directory) as entries:
        for entry in entries:
            budget[0] += 1
            if budget[0] > _MAX_ENTRIES:
                raise InventoryLimitError("Generated output inventory entry limit reached; retain all evidence.")
            yield directory / entry.name


def _receipt_kind(name):
    return next((kind for kind, _, pattern in _KINDS if pattern.fullmatch(name)), None)


def _folder_kind(name):
    return next((kind for kind, prefix, _ in _KINDS if name.startswith(prefix)), None)


def _prefix(kind):
    return next(prefix for candidate, prefix, _ in _KINDS if kind == candidate)


def inventory_generated_outputs(runtime, *, development_mode=False, confirmed=False):
    """List bounded metadata candidates from this runtime only.

    A folder without a linked candidate may be an incomplete or active
    publication, a torn receipt, or unfamiliar evidence. Never infer an
    abandoned operation, successful output, or permission to clean it.
    """
    _require(runtime, development_mode, confirmed)
    logs = runtime.checked_path("logs")
    work = runtime.checked_path("work")
    work_id, logs_id = directory_identity(work), directory_identity(logs)
    budget = [0]
    run_count = 0
    runs = {}
    folders = {}
    unreadable_runs = []
    for path in _entries(work, budget):
        if not path.name.startswith("gam-runtime-run-"):
            continue
        run_count += 1
        if run_count > _MAX_RUNS:
            raise InventoryLimitError("Generated run inventory limit reached; retain all evidence.")
        try:
            run_id = directory_identity(path)
            if run_id[0] != work_id[0]:
                raise ValueError("Generated run crossed the runtime volume.")
            run = RuntimeFixtureRun(runtime, path, run_id)
            discovered = {}
            for child in _entries(path, budget):
                kind = _folder_kind(child.name)
                if kind is None:
                    continue
                if len(folders) + len(discovered) >= _MAX_FOLDERS:
                    raise InventoryLimitError("Generated output folder inventory limit reached.")
                try:
                    folder_id = directory_identity(child)
                    if folder_id[0] != run_id[0]:
                        raise ValueError("Generated output folder crossed the runtime volume.")
                except (OSError, ValueError):
                    folder_id = None
                discovered[child] = (kind, folder_id)
            if directory_identity(path) != run_id:
                raise ValueError("Generated run changed during inventory.")
        except (OSError, ValueError):
            unreadable_runs.append(path)
            continue
        runs[path.name] = run
        folders.update(discovered)

    # Receipt metadata may associate a candidate with an observed folder,
    # but is never treated as valid completion evidence on its own.
    receipts = []
    references = {}
    run_receipts = {}
    for path in _entries(logs, budget):
        kind = _receipt_kind(path.name)
        if kind is None:
            continue
        if len(receipts) >= _MAX_RECEIPTS:
            raise InventoryLimitError("Generated output receipt inventory limit reached.")
        try:
            raw, _, _ = _checked_record(path)
            value = _decode(raw)
            run_raw = value["run"]
            if type(run_raw) is not str or not 0 < len(run_raw) <= 8192:
                raise ValueError("Missing exact run receipt.")
            run_value = json.loads(run_raw)
            if type(run_value) is not dict or type(run_value.get("run")) is not str:
                raise ValueError("Invalid run receipt.")
            run = runs[run_value["run"]]
            if run.directory.name not in run_receipts:
                run_receipts[run.directory.name] = run.receipt()
            if run_raw != run_receipts[run.directory.name]:
                raise ValueError("Run receipt does not match observed generated runtime.")
            name = _name(value["directory"], _prefix(kind))
            folder = run.directory / name
            folder_kind, folder_id = folders[folder]
            if folder_kind != kind or folder_id is None or _identity(value["directory_id"]) != folder_id:
                raise ValueError("Directory identity does not match observed candidate.")
            if directory_identity(folder) != folder_id:
                raise ValueError("Output candidate changed during association.")
            receipts.append(ReceiptCandidate(kind, path, folder, "Metadata associated; output not yet verified."))
            references.setdefault(folder, []).append(path)
        except (KeyError, TypeError, ValueError, OSError, RecursionError):
            receipts.append(ReceiptCandidate(kind, path, None, "Unlinked or unreadable receipt; retain for review."))

    output_folders = []
    for path, (kind, identity) in folders.items():
        related = tuple(sorted(references.get(path, ())))
        if identity is None:
            status = "unreadable_path"
        elif len(related) > 1:
            status = "ambiguous_receipts"
        elif related:
            status = "receipt_candidate"
        else:
            status = "no_linked_receipt"
        if identity is not None and directory_identity(path) != identity:
            raise ValueError("Generated output folder changed during inventory; refresh.")
        output_folders.append(FolderCandidate(kind, path, status, related))
    if (runtime.checked_path("work") != work or runtime.checked_path("logs") != logs
            or directory_identity(work) != work_id or directory_identity(logs) != logs_id):
        raise ValueError("Generated runtime directories changed during inventory.")
    return OutputInventory(
        tuple(sorted(receipts, key=lambda item: str(item.path))),
        tuple(sorted(output_folders, key=lambda item: str(item.path))),
        tuple(sorted(unreadable_runs)),
    )


def verify_inventory_receipt(runtime, kind, receipt_path, *, development_mode=False, confirmed=False):
    """Re-discover association and verify one exact output, with no adoption."""
    _require(runtime, development_mode, confirmed)
    if (type(kind) is not str or not isinstance(receipt_path, Path)
            or _receipt_kind(receipt_path.name) != kind
            or receipt_path.parent != runtime.checked_path("logs")):
        raise ValueError("Select an exact generated output receipt from this runtime.")
    inventory = inventory_generated_outputs(runtime, development_mode=True, confirmed=True)
    selected = next((r for r in inventory.receipts if r.path == receipt_path and r.kind == kind), None)
    if selected is None or selected.folder is None:
        raise ValueError("Receipt is missing, unreadable or not associated with a generated output.")
    folder = next(f for f in inventory.folders if f.path == selected.folder)
    if folder.status != "receipt_candidate" or folder.receipt_candidates != (receipt_path,):
        raise ValueError("Output receipt association is ambiguous; retain all evidence.")
    if kind == "backup_copy":
        value = verify_generated_import_backup_copy(runtime, receipt_path)
        run_data = json.loads(value["run"])
        path = runtime.checked_path("work") / run_data["run"] / value["directory"] / RESTORED
    elif kind == "spreadsheet_export":
        value = verify_generated_export(runtime, receipt_path)
        path = Path(value["result"]["file_path"])
    else:
        raise ValueError("Unknown generated output role.")
    if path.parent != selected.folder:
        raise ValueError("Receipt association changed during output verification; refresh.")
    return VerifiedOutput(kind, receipt_path, path, value["size"])
