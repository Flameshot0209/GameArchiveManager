"""Exact application-only installation/removal primitives for Windows Standard.

This backend never walks external game destinations or application user data.
Installer and uninstaller front ends must run separately from the installed
interpreter. An owned receipt survives partial removal and supports safe retry.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re

from .portable_bootstrap import canonical, check_path, package_use_lock, verify_payload
from .package_maintenance import (_COMPONENTS, _copy_candidate, _digest, _snapshot,
                                  _write_new)

_RECEIPT = "GAM-install.json"
_HEX = re.compile(r"[0-9a-f]{64}")


def _identity(path):
    info = check_path(path).stat()
    return [info.st_dev, info.st_ino]


def _walk_component(root, name):
    path = root / name
    if not path.exists() and not path.is_symlink():
        return {}, set()
    if name != "app":
        return {name: _digest(path)}, set()
    root_dir = check_path(path)
    files = {}
    directories = {"app"}
    def error(exc):
        raise exc
    for directory, dirs, names in os.walk(root_dir, followlinks=False, onerror=error):
        parent = check_path(directory)
        for child in dirs:
            directories.add(check_path(parent / child).relative_to(root).as_posix())
        for child in names:
            file = check_path(parent / child, file=True)
            files[file.relative_to(root).as_posix()] = _digest(file)
    return files, directories


def _inventory(root):
    result, directories = {}, set()
    for name in _COMPONENTS:
        files, dirs = _walk_component(root, name)
        result.update(files)
        directories.update(dirs)
    return result, directories


def install_standard_package(source, target, manifest_sha, *, confirmed=False):
    """Copy a reviewed Standard payload into a new dedicated directory."""
    if confirmed is not True:
        raise PermissionError("Explicit installation confirmation required")
    source, target = check_path(source), Path(target)
    if not target.is_absolute() or target.exists() or target.is_symlink():
        raise ValueError("Choose a new absolute installation directory")
    check_path(target.parent)
    if target == source or source in target.parents or target in source.parents:
        raise ValueError("Installation must be separate from reviewed input")
    verify_payload(source, manifest_sha, expected_edition="standard")
    source_snapshot = _snapshot(source)
    if source_snapshot["Launch-GAM.cmd"] is not None:
        raise ValueError("Standard installation requires a Standard launcher package")
    _copy_candidate(source, target)
    if _snapshot(target) != source_snapshot:
        raise ValueError("Installed package differs from reviewed source")
    verify_payload(target, manifest_sha, expected_edition="standard")
    files, directories = _inventory(target)
    _write_new(target / _RECEIPT, {"format": 1, "edition": "standard",
                                 "identity": _identity(target),
                                 "manifest_sha256": manifest_sha, "files": files,
                                 "directories": sorted(directories)})
    return target / _RECEIPT


def _safe_relative(name):
    if not isinstance(name, str) or len(name) > 512:
        return False
    parts = name.split("/")
    return (all(p and p not in (".","..") and not p.endswith((".", " "))
                and not any(c in '<>:"|?*\\' or ord(c) < 32 for c in p)
                for p in parts)
            and (len(parts) == 1 and name in _COMPONENTS or
                 len(parts) >= 2 and parts[0] == "app" and parts[1] in {"python", "site"}))


def _read_receipt(root):
    path = check_path(root / _RECEIPT, file=True)
    if path.stat().st_size > 16 * 1024**2:
        raise ValueError("Installation receipt exceeds bounds")
    raw = path.read_bytes()
    doc = json.loads(raw.decode("ascii"))
    if (type(doc) is not dict or set(doc) != {"format", "edition", "identity", "manifest_sha256", "files", "directories"}
            or canonical(doc) != raw or doc["format"] != 1 or doc["edition"] != "standard"
            or doc["identity"] != _identity(root) or not isinstance(doc["manifest_sha256"], str)
            or not _HEX.fullmatch(doc["manifest_sha256"]) or type(doc["files"]) is not dict
            or type(doc["directories"]) is not list):
        raise ValueError("Invalid installation ownership receipt")
    files, directories = doc["files"], doc["directories"]
    if (len(files) + len(directories) > 100010
            or any(not _safe_relative(k) or k == "app" or not isinstance(v, str) or not _HEX.fullmatch(v)
                   for k, v in files.items())
            or any(not _safe_relative(k) or k.split("/")[0] != "app" for k in directories)
            or len({k.casefold() for k in (*files, *directories)}) != len(files) + len(directories)
            or not {"GAM.exe", "Launch-GAM.py", "portable-manifest.json"}.issubset(files)
            or files["portable-manifest.json"] != doc["manifest_sha256"]):
        raise ValueError("Invalid installation file inventory")
    return doc


def uninstall_standard_application(root, *, confirmed=False):
    """Remove only unchanged exact installed members; retain everything else.

    Unknown/changed content does not get recursively removed. The receipt and
    persistent lease remain for audit/retry; the installed app files are gone
    on a complete pass. Game collection and state are always excluded.
    """
    if confirmed is not True:
        raise PermissionError("Explicit application removal confirmation required")
    root = check_path(root)
    with package_use_lock(root):
        files, dirs = _plan_standard_application_removal(root)
        return _remove_standard_application_locked(root, files, dirs)


def _plan_standard_application_removal(root):
    """Run with the package lease held; identify exact unchanged members."""
    doc = _read_receipt(root)
    if (root / "GAM-maintenance").exists() or (root / "GAM-maintenance").is_symlink():
        raise ValueError("Resolve package maintenance before uninstall")
    from .maintenance_worker import cleanup_completed_workers
    cleanup_completed_workers(root)
    files, dirs = _inventory(root)
    expected = doc["files"]
    if any(name not in expected or digest != expected[name] for name, digest in files.items()):
        raise ValueError("Unknown or modified installed component; all content retained")
    if not dirs.issubset(set(doc["directories"])):
        raise ValueError("Unknown directory in installed runtime; all content retained")
    return files, dirs


def _retire_empty_sessions(root):
    """Retire only empty, recognizable bootstrap-session directories.

    Windows may recreate its empty cache tree after the isolated Python
    temporary directory cleanup. Never remove files or traverse unfamiliar
    directories, junctions, or links. The caller holds the package lease.
    """
    allowed={(),("Microsoft",),("Microsoft","Windows"),("Microsoft","Windows","Caches")}
    for child in root.iterdir():
        if not re.fullmatch(r"[.]gam-session-[a-z0-9_]{8}",child.name):
            continue
        try:
            pending=[(child,())]
            removable=[]
            while pending:
                directory,relative=pending.pop()
                if relative not in allowed:
                    raise ValueError("Unrecognized session content")
                directory=check_path(directory)
                removable.append(directory)
                for member in directory.iterdir():
                    candidate=(*relative,member.name)
                    if candidate not in allowed:
                        raise ValueError("Unrecognized session content")
                    pending.append((member,candidate))
            # No deletion unless the full tree matched. rmdir cannot delete a
            # concurrently created file, even after this preflight.
            for directory in reversed(removable):
                check_path(directory).rmdir()
        except (OSError,ValueError):
            continue


def _remove_standard_application_locked(root, files, dirs):
    # Remove the native launcher last among files; preserve the receipt for
    # audit/retry and never recursively remove unrecognized content.
    for name, digest in sorted(files.items(), key=lambda row: (row[0] == "GAM.exe", row[0])):
        file = root / name
        if _digest(file) != digest:
            raise ValueError("Installed file changed during removal")
        file.unlink()
    for name in sorted(dirs, key=lambda v: (v.count("/"), v), reverse=True):
        check_path(root / name).rmdir()
    _retire_empty_sessions(root)
    return tuple(sorted(p.name for p in root.iterdir()
                        if p.name not in {_RECEIPT, "GAM-use.lock"}))


def finish_standard_removal(root):
    """Retire the small metadata only after app removal and unregistration.

    No other root entry is removed. A normal empty Standard directory can
    then be reinstalled; a user-owned or concurrently added file is preserved.
    """
    root = check_path(root)
    with package_use_lock(root):
        _read_receipt(root)
        if any((root / name).exists() or (root / name).is_symlink() for name in _COMPONENTS):
            raise ValueError("Application removal has not completed")
        _retire_empty_sessions(root)
        if {p.name for p in root.iterdir()} != {_RECEIPT, "GAM-use.lock"}:
            return False
        receipt = check_path(root / _RECEIPT, file=True)
        receipt.unlink()
    lock = check_path(root / "GAM-use.lock", file=True)
    if lock.stat().st_size == 0:
        lock.unlink()
    try:
        root.rmdir()
    except OSError:
        return False
    return True
