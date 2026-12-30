"""Explicit generated export into a new run-owned directory; no existing output adoption."""
from dataclasses import asdict
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from ..core.runtime_owned_directory import RuntimeOwnedDirectory
from ..core.runtime_root import RuntimeRoot
from ..core.runtime_run import RuntimeFixtureRun
from .generated_import_review import _read_exact
from .generated_library_placement import GeneratedLibraryPlacement
from .persistent_drive_registry import _ordinary_path
from .spreadsheet_export import _read_snapshot, _result, _write_csv_snapshot, _xlsx_snapshot_payload

_PREFIX = "gam-library-export-"
_SNAPSHOT = "export-source.sqlite3"
_PENDING = "spreadsheet.pending"
_MAX = 16 * 1024 * 1024
_RECEIPT = re.compile(r"gam-library-export-[0-9a-f]{32}\.json\Z")
_SHA = re.compile(r"[0-9a-f]{64}\Z")
_COUNTS = ("logical_games", "console_versions", "physical_owner_entries",
           "verification_events", "source_provenance_rows")


def _record(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _identity(value):
    if (type(value) is not list or len(value) != 2 or
            any(type(i) is not int or i < 0 for i in value) or not value[1]):
        raise ValueError("Invalid generated export file identity.")
    return tuple(value)


def _write_owned(owned, name, data):
    if type(data) is not bytes or not 0 < len(data) <= _MAX:
        raise ValueError("Generated export exceeds bounded size.")
    path, identity = owned.create_file(name)
    with path.open("rb+") as handle:
        info = os.fstat(handle.fileno())
        if (info.st_dev, info.st_ino) != identity or info.st_nlink != 1 or info.st_size != 0:
            raise ValueError("Generated export allocation changed.")
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    if _read_exact(owned.checked_file(name, identity), identity)[0] != data:
        raise ValueError("Generated export staged bytes changed.")
    return path, identity


def _source(placement):
    path = placement.require_library()
    if set(placement.owned.checked_directory().iterdir()) != {path}:
        raise ValueError("Unfamiliar generated library evidence; export refused.")
    data, identity, digest = _read_exact(path, placement._file_id)
    if digest != placement._digest:
        raise ValueError("Generated library changed before export.")
    placement.require_library(path)
    return data, identity, digest


def _publish(owned, name, identity, data):
    directory = owned.checked_directory()
    stage = owned.checked_file(_PENDING, identity)
    target = owned.file_path(name)
    if set(directory.iterdir()) != {stage}:
        raise ValueError("Unfamiliar generated export evidence; publication refused.")
    if _read_exact(stage, identity)[0] != data:
        raise ValueError("Generated export staging identity or bytes changed.")
    if os.name == "nt":
        # Windows rename within the same directory refuses an existing target.
        # No dependency on hard links and no replace fallback.
        os.rename(stage, target)
    elif os.name == "posix":
        # POSIX rename can silently replace; use atomic no-clobber linking.
        os.link(stage, target)
        for path in (stage, target):
            _ordinary_path(path)
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 2 or
                    (info.st_dev, info.st_ino) != identity):
                raise ValueError("Generated export link identity changed; retain evidence.")
        if set(owned.checked_directory().iterdir()) != {stage, target}:
            raise ValueError("Unfamiliar generated export publication evidence.")
        stage.unlink()
    else:
        raise OSError("No qualified no-overwrite publication primitive.")
    if set(owned.checked_directory().iterdir()) != {target}:
        raise ValueError("Generated export publication is incomplete.")
    if _read_exact(owned.checked_file(name, identity), identity)[0] != data:
        raise ValueError("Generated export published bytes changed.")
    return target


def export_generated_library(placement, kind, *, development_mode=False, confirmed=False, resource_gate=None):
    if development_mode is not True or confirmed is not True:
        raise PermissionError("Explicit generated spreadsheet export confirmation required.")
    if type(placement) is not GeneratedLibraryPlacement or type(kind) is not str or kind not in ("csv", "xlsx"):
        raise ValueError("Exact generated library and CSV/XLSX type required.")
    from ..core.runtime_workload_gate import optional_workload_admission
    resource_gate = placement.run.require_workload_gate(resource_gate)
    with optional_workload_admission(placement.run.runtime, resource_gate, "export",
                                     development_mode=True, confirmed=True):
        return _export_generated_library(placement, kind)


def _export_generated_library(placement, kind):
    original = _source(placement)
    run = placement.run
    owned = RuntimeOwnedDirectory.create(run, _PREFIX, confirmed=True, development_mode=True)
    try:
        snapshot_path, snapshot_id = _write_owned(owned, _SNAPSHOT, original[0])
        snap = _read_snapshot(snapshot_path)
        if _read_exact(owned.checked_file(_SNAPSHOT, snapshot_id), snapshot_id)[0] != original[0]:
            raise ValueError("Generated export snapshot changed during read.")
        if kind == "csv":
            buffer = io.BytesIO()
            _write_csv_snapshot(snap, buffer)
            data = buffer.getvalue()
        else:
            data = _xlsx_snapshot_payload(snap)
        stage, identity = _write_owned(owned, _PENDING, data)
        if (set(owned.checked_directory().iterdir()) != {snapshot_path, stage} or
                _source(placement) != original):
            raise ValueError("Generated library or export staging evidence changed.")
        owned.checked_file(_SNAPSHOT, snapshot_id).unlink()
        output = _publish(owned, "library." + kind, identity, data)
        if _source(placement) != original:
            raise ValueError("Generated library changed before export receipt.")
        result = _result(snap, str(output), kind)
        receipt = {"version": 1, "run": run.receipt(), "directory": owned.path.name,
                   "directory_id": list(owned.identity), "file_id": list(identity),
                   "size": len(data), "sha256": sha256(data).hexdigest(),
                   "source_sha256": original[2], "result": asdict(result)}
        raw = _record(receipt)
        if not 0 < len(raw) <= 65536:
            raise ValueError("Generated export receipt exceeds bounds.")
        logs = run.runtime.checked_path("logs")
        anchor = logs / (_PREFIX + uuid4().hex + ".json")
        # Publish only after the data is complete. A torn receipt, missing
        # file, or orphaned directory is not a successful application export.
        with anchor.open("xb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        if _read_exact(anchor)[0] != raw or verify_generated_export(run.runtime, anchor) != receipt:
            raise ValueError("Generated export receipt failed validation.")
        return result, anchor
    except BaseException as exc:
        print(f"Retained incomplete generated export evidence: {owned.path}", flush=True)
        if not isinstance(exc, Exception):
            raise
        raise RuntimeError(f"Generated export did not complete; evidence retained: {owned.path}: {exc}") from exc


def verify_generated_export(runtime, anchor):
    """Read an exact same-runtime completion receipt and output; never adopt or restore data."""
    if (type(runtime) is not RuntimeRoot or not isinstance(anchor, Path)
            or anchor.parent != runtime.checked_path("logs") or not _RECEIPT.fullmatch(anchor.name)):
        raise ValueError("Exact same-runtime generated export receipt required.")
    if not 0 < anchor.lstat().st_size <= 65536:
        raise ValueError("Invalid generated export receipt size.")
    raw, aid, _ = _read_exact(anchor)
    if not 0 < len(raw) <= 65536:
        raise ValueError("Invalid generated export receipt size.")
    value = json.loads(raw)
    if (type(value) is not dict or _record(value) != raw
            or set(value) != {"version", "run", "directory", "directory_id", "file_id",
                              "size", "sha256", "source_sha256", "result"}
            or type(value["version"]) is not int or value["version"] != 1):
        raise ValueError("Invalid generated export receipt.")
    run = RuntimeFixtureRun.reopen(value["run"], development_mode=True)
    if run.runtime.root != runtime.root or run.runtime.runtime_id != runtime.runtime_id or run.runtime.config != runtime.config:
        raise ValueError("Generated export receipt belongs to another runtime.")
    name = value["directory"]
    if (type(name) is not str or not name.startswith(_PREFIX) or Path(name).name != name
            or any(c in name for c in ("/", "\\", ":"))):
        raise ValueError("Invalid generated export directory.")
    owned = RuntimeOwnedDirectory(run, run.checked_directory() / name, _PREFIX, _identity(value["directory_id"]))
    result = value["result"]
    if (type(result) is not dict or set(result) != {"file_path", "file_type", *_COUNTS}
            or result["file_type"] not in ("csv", "xlsx") or
            any(type(result[key]) is not int or result[key] < 0 for key in _COUNTS)
            or type(value["size"]) is not int or not 0 < value["size"] <= _MAX
            or any(type(value[key]) is not str or not _SHA.fullmatch(value[key]) for key in ("sha256", "source_sha256"))):
        raise ValueError("Invalid generated export result.")
    name = "library." + result["file_type"]
    identity = _identity(value["file_id"])
    output = owned.checked_file(name, identity)
    if (result["file_path"] != str(output) or set(owned.checked_directory().iterdir()) != {output}):
        raise ValueError("Generated export output placement changed.")
    data, _, digest = _read_exact(output, identity)
    if (len(data) != value["size"] or digest != value["sha256"] or _read_exact(anchor, aid)[0] != raw
            or _read_exact(owned.checked_file(name, identity), identity)[2] != digest
            or set(owned.checked_directory().iterdir()) != {output}):
        raise ValueError("Generated export receipt or output bytes changed.")
    return value
