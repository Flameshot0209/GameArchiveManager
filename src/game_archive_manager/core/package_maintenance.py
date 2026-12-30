"""Offline package replacement transaction; no access to application data or games.

A separate maintenance executable must call this after GAM and its launcher exit.
A permanent OS package lease excludes GAM while components move. Backups and
interrupted evidence are retained, rather than guessing which files to delete.
"""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import re

from .portable_bootstrap import canonical, check_path, inventory, package_use_lock, verify_payload
from .package_files import copy_tree as _copy_tree

_COMPONENTS = ("app", "Launch-GAM.py", "Launch-GAM.cmd", "portable-manifest.json", "GAM.exe")
_REQUIRED = set(_COMPONENTS) - {"Launch-GAM.cmd"}
_TRANSACTION = "GAM-maintenance"
_HEX = re.compile(r"[0-9a-f]{64}")


def _digest(path):
    path = check_path(path, file=True)
    before = path.stat()
    digest = sha256()
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if (opened.st_dev, opened.st_ino, opened.st_size) != (before.st_dev, before.st_ino, before.st_size):
            raise ValueError("Package component identity changed")
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    after = check_path(path, file=True).stat()
    if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
            after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
        raise ValueError("Package component changed")
    return digest.hexdigest()


def _component(root, name):
    path = root / name
    if not path.exists() and not path.is_symlink():
        return None
    if name == "app":
        check_path(path)
        if {p.name for p in path.iterdir()} != {"python", "site"}:
            raise ValueError("Unexpected data in sealed runtime root; retained")
        return inventory(path)["sha256"]
    return _digest(path)


def _snapshot(root):
    result = {name: _component(root, name) for name in _COMPONENTS}
    if any(result[name] is None for name in _REQUIRED):
        raise ValueError("Complete branded GAM package required")
    return result


def _assert_component(root, name, expected):
    if _component(root, name) != expected:
        raise ValueError(f"Unexpected package component {name}; retained for review")


def _write_new(path, value):
    with path.open("xb") as stream:
        stream.write(canonical(value))
        stream.flush()
        os.fsync(stream.fileno())


def _read_plan(transaction):
    path = check_path(transaction / "plan.json", file=True)
    if path.stat().st_size > 8192:
        raise ValueError("Maintenance plan exceeds bounds")
    raw = path.read_bytes()
    value = json.loads(raw.decode("ascii"))
    if (type(value) is not dict or set(value) != {"format", "old", "new", "old_manifest", "new_manifest"}
            or value["format"] != 1 or canonical(value) != raw):
        raise ValueError("Invalid maintenance plan")
    for key in ("old", "new"):
        row = value[key]
        if (type(row) is not dict or set(row) != set(_COMPONENTS)
                or any(not isinstance(row[n], str) or not _HEX.fullmatch(row[n]) for n in _REQUIRED)
                or (row["Launch-GAM.cmd"] is not None and
                    (not isinstance(row["Launch-GAM.cmd"], str) or not _HEX.fullmatch(row["Launch-GAM.cmd"])))):
            raise ValueError("Invalid maintenance component inventory")
        if value[key + "_manifest"] != row["portable-manifest.json"]:
            raise ValueError("Invalid maintenance manifest identity")
    return value


def _move(source, destination):
    if destination.exists() or destination.is_symlink():
        raise ValueError("Maintenance must not overwrite an existing component")
    check_path(destination.parent)
    source.rename(destination)


def _restore(root, transaction, plan):
    old = check_path(transaction / "old")
    new = check_path(transaction / "new")
    for name in reversed(_COMPONENTS):
        before, after = plan["old"][name], plan["new"][name]
        backup = _component(old, name)
        if backup is not None:
            if backup != before:
                raise ValueError("Rollback backup changed; retained")
            live = _component(root, name)
            if live is not None:
                if live != after:
                    raise ValueError("Unknown live component; not overwritten")
                _assert_component(new, name, None)
                _move(root / name, new / name)
            else:
                _assert_component(new, name, after)
            _move(old / name, root / name)
        elif before is None:
            live = _component(root, name)
            if live is not None:
                if live != after:
                    raise ValueError("Unknown live component; not overwritten")
                _assert_component(new, name, None)
                _move(root / name, new / name)
        else:
            _assert_component(root, name, before)
            _assert_component(new, name, after)
    if _snapshot(root) != plan["old"]:
        raise ValueError("Restored package does not match prior inventory")
    verify_payload(root, plan["old_manifest"])
    if not (transaction / "restored.json").exists():
        _write_new(transaction / "restored.json", {"format": 1, "restored": True})


def _copy_candidate(candidate, target):
    target.mkdir()
    for name in _COMPONENTS:
        expected = _component(candidate, name)
        if expected is None:
            continue
        if name == "app":
            _copy_tree(candidate / name, target / name)
        else:
            with (candidate / name).open("rb") as source, (target / name).open("xb") as result:
                for block in iter(lambda: source.read(1024*1024), b""):
                    result.write(block)
                result.flush()
                os.fsync(result.fileno())
        _assert_component(target, name, expected)


def apply_signed_update(root, old_manifest, payload, *, confirmed=False, **trust):
    """Apply a newly authenticated staged package, retaining an exact old copy.

    Confirmation and an unused maintenance transaction are required. Any
    interruption after plan creation is recoverable without contacting a server.
    """
    from .signed_updates import unpack_verified_update, verify_release
    if confirmed is not True:
        raise PermissionError("Explicit maintenance confirmation required")
    root = check_path(root)
    payload = check_path(payload, file=True)
    with package_use_lock(root):
        transaction = root / _TRANSACTION
        if transaction.exists() or transaction.is_symlink():
            raise ValueError("Prior maintenance transaction requires inspection")
        verify_payload(root, old_manifest, expected_edition=trust.get("edition"))
        before = _snapshot(root)
        metadata = check_path(payload.parent / "release.json", file=True)
        signature = check_path(payload.parent / "release.sig", file=True)
        if metadata.stat().st_size > 16 * 1024 or signature.stat().st_size != 64:
            raise ValueError("Invalid staged release metadata bounds")
        release = verify_release(metadata.read_bytes(), signature.read_bytes(), **trust)
        candidate = unpack_verified_update(payload, **trust)
        after = _snapshot(candidate)
        transaction.mkdir()
        (transaction / "old").mkdir()
        new = transaction / "new"
        _copy_candidate(candidate, new)
        if _snapshot(new) != after:
            raise ValueError("Copied update inventory changed")
        verify_payload(new, release.runtime_manifest_sha256,
                       expected_edition=release.edition, expected_version=release.version)
        plan = {"format": 1, "old": before, "new": after, "old_manifest": old_manifest,
                "new_manifest": release.runtime_manifest_sha256}
        _write_new(transaction / "plan.json", plan)
        try:
            for name in _COMPONENTS:
                _assert_component(root, name, before[name])
                _assert_component(new, name, after[name])
                if before[name] is not None:
                    _move(root / name, transaction / "old" / name)
                if after[name] is not None:
                    _move(new / name, root / name)
            if _snapshot(root) != after:
                raise ValueError("Installed update differs from authenticated candidate")
            verify_payload(root, release.runtime_manifest_sha256,
                           expected_edition=release.edition, expected_version=release.version)
            _write_new(transaction / "applied.json", {"format": 1, "applied": True})
        except Exception:
            _restore(root, transaction, plan)
            raise
        return release.version


def rollback_package_update(root, *, confirmed=False):
    """Restore exact old components after an interruption or failed startup."""
    if confirmed is not True:
        raise PermissionError("Explicit rollback confirmation required")
    root = check_path(root)
    with package_use_lock(root):
        transaction = check_path(root / _TRANSACTION)
        plan = _read_plan(transaction)
        if (transaction / "finalizing.json").exists() or (transaction / "finalizing.json").is_symlink():
            raise ValueError("Successful update finalization has begun; finish it before other maintenance")
        _restore(root, transaction, plan)
        return plan["old_manifest"]

def mark_runtime_ready(root, manifest):
    """Record a new runtime reaching its real workspace, under its use lease."""
    root = check_path(root)
    transaction = root / _TRANSACTION
    if not transaction.exists():
        return False
    transaction = check_path(transaction)
    plan = _read_plan(transaction)
    if manifest != plan["new_manifest"] or (transaction / "restored.json").exists():
        return False
    applied = check_path(transaction / "applied.json", file=True)
    if applied.read_bytes() != canonical({"format": 1, "applied": True}):
        raise ValueError("Invalid update application receipt")
    marker = transaction / "ready.json"
    expected = {"format": 1, "runtime_manifest": manifest}
    if marker.exists():
        if check_path(marker, file=True).read_bytes() != canonical(expected):
            raise ValueError("Unfamiliar startup receipt")
    else:
        _write_new(marker, expected)
    return True


def finalize_package_update(root, *, confirmed_success=False):
    """Commit success after real startup and retire exact rollback bytes.

    The exclusive package lease requires the new workspace to have closed.
    Safety takes priority over cleanup: interrupted retired evidence cannot
    block the next update, and unfamiliar files are never deleted.
    """
    if confirmed_success is not True:
        raise PermissionError("Confirm the updated workspace started successfully")
    from uuid import uuid4
    from .standard_installation import _read_receipt, _inventory, _identity
    root = check_path(root)
    with package_use_lock(root):
        transaction = check_path(root / _TRANSACTION)
        plan = _read_plan(transaction)
        if (check_path(transaction / "ready.json", file=True).read_bytes()
                != canonical({"format": 1, "runtime_manifest": plan["new_manifest"]})
                or check_path(transaction / "applied.json", file=True).read_bytes()
                != canonical({"format": 1, "applied": True})
                or (transaction / "restored.json").exists()):
            raise ValueError("A verified successful startup is required")
        if _snapshot(root) != plan["new"]:
            raise ValueError("Updated runtime changed before finalization")
        verify_payload(root, plan["new_manifest"])
        old = check_path(transaction / "old")
        new = check_path(transaction / "new")
        if _snapshot(old) != plan["old"] or any(new.iterdir()):
            raise ValueError("Unexpected rollback evidence; retained")
        verify_payload(old, plan["old_manifest"])
        finalizing = transaction / "finalizing.json"
        required = {"old", "new", "plan.json", "applied.json", "ready.json"}
        entries = {p.name for p in transaction.iterdir()}
        if entries not in (required, required | {"finalizing.json"}):
            raise ValueError("Unfamiliar maintenance evidence; retained")
        proof = {"format": 1, "runtime_manifest": plan["new_manifest"]}
        if finalizing.exists() or finalizing.is_symlink():
            if check_path(finalizing, file=True).read_bytes() != canonical(proof):
                raise ValueError("Unfamiliar finalization receipt")
        else:
            _write_new(finalizing, proof)
        files, dirs = _inventory(old)
        receipt = root / "GAM-install.json"
        if receipt.exists() or receipt.is_symlink():
            prior = _read_receipt(root)
            if prior["manifest_sha256"] not in {plan["old_manifest"], plan["new_manifest"]}:
                raise ValueError("Standard installation receipt does not match update")
            current_files, current_dirs = _inventory(root)
            updated = {"format": 1, "edition": "standard", "identity": _identity(root),
                       "manifest_sha256": plan["new_manifest"], "files": current_files,
                       "directories": sorted(current_dirs)}
            stage = root / "GAM-install.receipt.pending"
            if stage.exists() or stage.is_symlink():
                if check_path(stage, file=True).read_bytes() != canonical(updated):
                    raise ValueError("Unfamiliar pending installation receipt")
            else:
                _write_new(stage, updated)
            os.replace(stage, receipt)
            if os.name == "nt":
                from .portable_bootstrap import runtime_version
                from .windows_registration import refresh_standard_version
                refresh_standard_version(root, runtime_version(root / "app/site"), confirmed=True)
        # Once committed, an interruption in exact cleanup cannot block startup
        # or future maintenance. Never traverse the application data directory.
        retired = root / ("GAM-maintenance-retired-" + uuid4().hex)
        _move(transaction, retired)
        old = retired / "old"
        for name, digest in files.items():
            file = old / name
            if _digest(file) != digest:
                raise ValueError("Retired component changed; retained")
            file.unlink()
        for name in sorted(dirs, key=lambda v: (v.count("/"), v), reverse=True):
            check_path(old / name).rmdir()
        old.rmdir()
        check_path(retired / "new").rmdir()
        for name in ("ready.json", "applied.json", "finalizing.json", "plan.json"):
            check_path(retired / name, file=True).unlink()
        retired.rmdir()
        return plan["new_manifest"]

def recover_package_update(root, *, confirmed=False):
    """Recover using an independent worker even when the live app cannot start."""
    if confirmed is not True:
        raise PermissionError("Explicit recovery confirmation required")
    root = check_path(root)
    transaction = check_path(root / _TRANSACTION)
    if ((transaction / "ready.json").exists() and not (transaction / "restored.json").exists()
            or (transaction / "finalizing.json").exists()):
        finalize_package_update(root, confirmed_success=True)
        return "Verified update successfully finalized."
    rollback_package_update(root, confirmed=True)
    retire_rolled_back_update(root, confirmed=True)
    return "Previous verified application package restored."


def retire_rolled_back_update(root, *, confirmed=False):
    """Move completed rollback evidence out of the active transaction slot."""
    if confirmed is not True:
        raise PermissionError("Explicit completed rollback retirement required")
    from uuid import uuid4
    root = check_path(root)
    with package_use_lock(root):
        transaction = check_path(root / _TRANSACTION)
        plan = _read_plan(transaction)
        if check_path(transaction / "restored.json", file=True).read_bytes() != canonical({"format": 1, "restored": True}):
            raise ValueError("Rollback has not been verified")
        if _snapshot(root) != plan["old"] or _snapshot(check_path(transaction / "new")) != plan["new"]:
            raise ValueError("Unexpected rollback evidence; retained")
        verify_payload(root, plan["old_manifest"])
        if any(check_path(transaction / "old").iterdir()):
            raise ValueError("Unexpected prior runtime evidence")
        # Retain failed candidate and evidence without blocking subsequent
        # updates; no unverified recursive cleanup.
        retired = root / ("GAM-rollback-evidence-" + uuid4().hex)
        _move(transaction, retired)
        return retired
