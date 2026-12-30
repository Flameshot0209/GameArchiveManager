"""Resume an exact interrupted, automatically authorized generated extraction.

Only the exact original runtime, saved plan, independent locator and process
generation are accepted. No real archives, untracked files, arbitrary paths,
source deletion, or replay of unfinished downloads. The original extraction
attempt remains evidence; a fresh attempt publishes new verified output.
"""
import json
import os
from pathlib import Path
import re
import sqlite3
from hashlib import sha256
import sys

from ..core.runtime_run import RuntimeFixtureRun, recovery_workload_admission
from ..core.runtime_workload_gate import _nonblocking_lock
from .native_restart_recovery import (NativeRecoveryTicket, _open_ticket, _load,
    inspect_native_restart, confirm_native_recovery_step, acknowledge_native_restart_release)
from .native_recovery_actions import CAPACITY_STEPS
from .synthetic_finalization import _read_regular
from .persistent_drive_registry import _ordinary_path
from .generated_library_placement import GeneratedLibraryPlacement
from .generated_reviewed_library import reopen_reviewed_library
from .generated_archive_registration import _commit_verified_member

_DEV = {"development_mode": True}
_CONFIRM = {"confirmed": True, "writes_stopped": True}
_LIMIT = 65536
_PREFIX = "gam-owner-batch-evidence-"
_OWNER = re.compile(r"recovery-owner-([0-9]{4})[.]json\Z")


def _process_generation(pid):
    """Return exact live-process creation identity, None only for proved absence."""
    if type(pid) is not int or pid <= 0:
        raise ValueError("Invalid original process ID.")
    if os.name == "nt":
        import ctypes as c
        from ctypes import wintypes as w
        k = c.WinDLL("kernel32", use_last_error=True)
        k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        k.OpenProcess.restype = w.HANDLE
        k.CloseHandle.argtypes = [w.HANDLE]
        k.GetProcessTimes.argtypes = [w.HANDLE, *([c.POINTER(w.FILETIME)] * 4)]
        k.GetProcessTimes.restype = w.BOOL
        handle = k.OpenProcess(0x1000, False, pid)
        if not handle:
            if c.get_last_error() == 87:  # ERROR_INVALID_PARAMETER: no such process.
                return None
            raise OSError("Cannot independently verify original process identity.")
        try:
            times = [w.FILETIME() for _ in range(4)]
            if not k.GetProcessTimes(handle, *(c.byref(x) for x in times)):
                raise OSError("Cannot read original process creation time.")
            return f"win:{(times[0].dwHighDateTime << 32) | times[0].dwLowDateTime}"
        finally:
            k.CloseHandle(handle)
    if sys.platform.startswith("linux"):
        try:
            raw = (Path("/proc") / str(pid) / "stat").read_text()
        except FileNotFoundError:
            return None
        fields = raw[raw.rfind(")") + 2:].split()
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        return f"linux:{boot}:{fields[19]}"
    raise OSError("Process identity proof unsupported on this host.")


def batch_owner():
    generation = _process_generation(os.getpid())
    if generation is None:
        raise OSError("Cannot identify the current acquisition process.")
    return {"pid": os.getpid(), "generation": generation}


def _require_stopped(owner):
    if (type(owner) is not dict or set(owner) != {"pid", "generation"}
            or type(owner["generation"]) is not str or not owner["generation"]):
        raise ValueError("Original process identity unavailable.")
    if _process_generation(owner["pid"]) == owner["generation"]:
        raise ValueError("Original acquisition/recovery process is still alive.")


def _read_json(path):
    identity, raw = _read_regular(path, _LIMIT)
    value = json.loads(raw)
    if type(value) is not dict:
        raise ValueError("Invalid generated batch receipt.")
    return value, identity, sha256(raw).hexdigest()


def _write(directory, name, value):
    path = directory / name
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if len(raw) > _LIMIT:
        raise ValueError("Generated recovery receipt exceeds its bound.")
    with path.open("xb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    if _read_regular(path, _LIMIT)[1] != raw:
        raise ValueError("Generated recovery receipt changed while saving.")
    return path


def _batch(directory, current_run, resource_gate):
    """Validate one original batch; no inferred authority for old unbound plans."""
    _ordinary_path(directory)
    if not directory.name.startswith(_PREFIX) or directory.parent.parent != current_run.runtime.checked_path("work"):
        raise ValueError("Foreign generated batch location.")
    raw = _read_regular(directory / "runtime-receipt.json", _LIMIT)[1]
    old = RuntimeFixtureRun.reopen(raw.decode("utf-8"), **_DEV)
    if old.runtime.runtime_id != current_run.runtime.runtime_id or old.directory != directory.parent:
        raise ValueError("Batch belongs to another runtime.")
    old.require_directory(directory, _PREFIX)
    old.require_workload_gate(resource_gate)
    plan, _, digest = _read_json(directory / "batch-plan.json")
    if (plan.get("version") != 2 or plan.get("generated_only") is not True
            or plan.get("directory_identity") != [directory.stat().st_dev, directory.stat().st_ino]
            or type(plan.get("jobs")) is not list or not 0 < len(plan["jobs"]) <= 100):
        raise ValueError("Exact generated automatic batch authorization required.")
    if (directory / "batch-end.json").exists():
        raise ValueError("Batch ended normally or was stopped by the owner.")
    _require_stopped(plan["owner"])
    owners = sorted(p for p in directory.iterdir() if _OWNER.fullmatch(p.name))
    if owners:
        latest, _, _ = _read_json(owners[-1])
        if latest.get("plan_sha256") != digest:
            raise ValueError("Recovery owner belongs to a different plan.")
        _require_stopped(latest["owner"])
    unfinished = [n for n in range(1, len(plan["jobs"]) + 1)
                  if (directory / f"extraction-{n}.json").is_file()
                  and not (directory / f"completed-{n}.json").exists()]
    if len(unfinished) != 1:
        raise ValueError("No single recoverable extraction in the saved batch.")
    serial = unfinished[0]
    loc, _, _ = _read_json(directory / f"extraction-{serial}.json")
    ticket = NativeRecoveryTicket(Path(loc["ticket"]), loc["sha256"])
    root, _, _, material = _load(ticket, old)
    job = plan["jobs"][serial-1]
    if (type(job) is not list or len(job) != 3
            or material["source"]["flag_id"] != job[0]
            or material["source"]["candidate_id"] != job[1]
            or Path(plan["library_path"]) != root / "generated-library.sqlite3"):
        raise ValueError("Recovery locator does not belong to the authorized batch job.")
    return old, plan, digest, serial, ticket, owners


def discover_recoverable_batches(current_run, resource_gate):
    """Scan only generated runtime-owned receipt directories, never archives."""
    if current_run is None:
        return ()
    work = current_run.runtime.checked_path("work")
    runs = tuple(work.iterdir())
    if len(runs) > 4096:
        raise ValueError("Generated runtime run history exceeds recovery bound.")
    found = []
    for run in runs:
        if not run.name.startswith("gam-runtime-run-") or run == current_run.directory:
            continue
        try:
            _ordinary_path(run)
            dirs = tuple(run.iterdir())
            if len(dirs) > 4096:
                continue
        except (OSError, ValueError):
            continue
        for directory in dirs:
            if directory.name.startswith(_PREFIX):
                try:
                    _batch(directory, current_run, resource_gate)
                except (OSError, ValueError, RuntimeError, TypeError, KeyError, sqlite3.Error):
                    continue  # Old, active or unqualified evidence remains untouched.
                found.append(directory)
    return tuple(sorted(found))


def recover_batch_extraction(directory, current_run, resource_gate, *, confirmed=False):
    """Recover one exact interrupted extraction and register only verified completion."""
    if confirmed is not True:
        raise PermissionError("Explicit automatic generated recovery authorization required.")
    old, plan, digest, serial, ticket, owners = _batch(directory, current_run, resource_gate)
    lock = directory / "recovery-lock.json"
    if not lock.exists():
        try:
            _write(directory, lock.name, {"plan_sha256": digest})
        except FileExistsError:
            pass
    value, lock_id, _ = _read_json(lock)
    if value != {"plan_sha256": digest}:
        raise ValueError("Original batch recovery lock changed.")
    with lock.open("r+b") as handle:
        info = os.fstat(handle.fileno())
        if (info.st_dev, info.st_ino) != lock_id:
            raise ValueError("Original batch recovery lock replaced.")
        _nonblocking_lock(handle)
        old, plan, digest, serial, ticket, owners = _batch(directory, current_run, resource_gate)
        number = int(_OWNER.fullmatch(owners[-1].name)[1]) + 1 if owners else 1
        if number > 9999:
            raise ValueError("Recovery owner history full.")
        _write(directory, f"recovery-owner-{number:04d}.json",
               {"plan_sha256": digest, "owner": batch_owner()})
        kwargs = dict(runtime_run=old, resource_gate=resource_gate, **_DEV)
        report = inspect_native_restart(ticket, **kwargs)
        extraction_runs = 0
        for _ in range(8):
            if report.job.state == "finished" and report.job.outcome == "completed":
                break
            if report.acknowledgement_review_sha256 is not None:
                report = acknowledge_native_restart_release(ticket,
                    report.acknowledgement_review_sha256, **kwargs, **_CONFIRM)
                continue
            step = report.next_step
            if step is None:
                raise ValueError(report.recovery_note or "No safe automatic recovery action.")
            if step.action == "retry" and extraction_runs:
                raise ValueError("Fresh extraction failed; further retries require review.")
            if step.action == "extract":
                extraction_runs += 1
            report = confirm_native_recovery_step(ticket, step.action, step.review_sha256,
                capacity_authorized=step.action in CAPACITY_STEPS, **kwargs, **_CONFIRM)
        else:
            raise ValueError("Generated recovery exceeded its transition bound.")
        if report.inspection is None or report.inspection.status != "validated_complete":
            raise ValueError("Recovered output is not independently verified.")
        # Use latest verified copy for preceding jobs. Never overwrite a previous
        # registered copy, nor import a caller-supplied path or original library.
        prior = None
        prior_receipt = plan.get("initial_registration_receipt")
        if serial > 1:
            previous, _, _ = _read_json(directory / f"completed-{serial-1}.json")
            prior_receipt = previous.get("library_receipt")
            if not prior_receipt:
                raise ValueError("Earlier registration evidence missing.")
        placement = GeneratedLibraryPlacement(old, resource_gate=resource_gate, confirmed=True, **_DEV)
        if prior_receipt:
            prior = reopen_reviewed_library(prior_receipt, placement, confirmed=True)
            if prior.run.directory != old.directory:
                raise ValueError("Earlier registration belongs to another acquisition run.")
        original = Path(plan["library_path"])
        def original_library():
            _, raw = _read_regular(original, 16 * 1024 * 1024)
            if sha256(raw).hexdigest() != plan["library_sha256"]:
                raise ValueError("Original generated acquisition library changed.")
            return prior.require_library() if prior is not None else original
        with recovery_workload_admission(old, resource_gate, **_DEV):
            with _open_ticket(ticket, old) as frame:
                state = frame.inspect()
                if state.report != report:
                    raise ValueError("Recovery evidence changed before registration.")
                _, flag = frame.verifier.observation()
                members = flag.extraction_intent.members
                if len(members) != 1:
                    raise ValueError("Exact single generated extracted member required.")
                saved, receipt, record = _commit_verified_member(placement, state.actual[0], members[0],
                    report.inspection, original_library, lambda: frame.inspect().report.inspection)
        completion = {"flag_id": flag.flag_id, "job_id": report.job.demand.job_id,
                      "outcome": "completed", "source_retained": True, "recovered": True,
                      "library_receipt": str(receipt), "library_sha256": saved._digest,
                      "version_id": record["version_id"], "output": record["file_path"],
                      "sha256": record["sha256"], "bytes": record["size_bytes"]}
        _write(directory, f"completed-{serial}.json", completion)
        _write(directory, "batch-end.json", {"recovered": serial, "unstarted_jobs": len(plan["jobs"])-serial})
        return saved, receipt, completion
