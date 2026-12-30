"""Small, independent Standard uninstaller worker outside the installed runtime."""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
from time import monotonic, sleep

from .package_files import copy_tree
from .package_maintenance import _digest, _write_new
from .portable_bootstrap import canonical, check_path, inventory, verify_payload, package_use_lock
from .standard_installation import (_read_receipt, finish_standard_removal,
                                    _plan_standard_application_removal, _remove_standard_application_locked)
from .standard_data_removal import remove_standard_data

_MODULES = ("__init__.py", "core/__init__.py", "core/portable_bootstrap.py",
            "core/package_files.py", "core/package_maintenance.py", "core/standard_installation.py",
            "core/standard_data_removal.py", "core/application_layout.py", "core/state_format.py",
            "core/tool_discovery_record.py",
            "core/windows_registration.py", "core/maintenance_worker.py")


def build_worker(root, site, target, *, include_update=False):
    """Copy the verified interpreter and required application maintenance code."""
    root = check_path(root)
    site = check_path(site)
    if site != root / "app/site":
        raise ValueError("Maintenance must use the verified package site")
    target = check_path(target)
    allowed_child = include_update and target.parent == root and target.name.startswith("GAM-update-worker-")
    if any(target.iterdir()) or root == target or (root in target.parents and not allowed_child):
        raise ValueError("Maintenance requires an empty independent worker directory")
    copy_tree(root / "app/python", target / "python")
    manifest = json.loads(check_path(root / "portable-manifest.json", file=True).read_bytes())
    if inventory(target / "python") != manifest["python"]:
        raise ValueError("Independent maintenance interpreter differs from sealed runtime")
    package = target / "site/game_archive_manager"
    if not include_update:
        # Data validators have lazy imports across the application package.
        # Copy its exact verified inventory, not third-party GUI dependencies.
        source = check_path(site / "game_archive_manager")
        expected = inventory(source)
        package.parent.mkdir()
        copy_tree(source, package)
        if inventory(package) != expected or inventory(source) != expected:
            raise ValueError("Maintenance application package changed during staging")
        return target / "python/python.exe", target / "site"
    package.mkdir(parents=True)
    modules = _MODULES
    if include_update:
        modules += ("core/signed_updates.py", "core/release_channel.py",
                    "library/__init__.py", "library/authorized_transport.py")
    for name in modules:
        source = check_path(site / "game_archive_manager" / name, file=True)
        destination = package / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        expected = _digest(source)
        with destination.open("xb") as stream:
            stream.write(source.read_bytes())
        if _digest(destination) != expected or _digest(source) != expected:
            raise ValueError("Maintenance source changed during staging")
    if include_update:
        for name in ("cryptography", "cffi", "pycparser"):
            source, destination = site / name, target / "site" / name
            expected = inventory(source)
            copy_tree(source, destination)
            if inventory(destination) != expected:
                raise ValueError("Maintenance dependency differs from verified source")
        backends = tuple(site.glob("_cffi_backend*.pyd"))
        if len(backends) != 1:
            raise ValueError("Exact isolated cryptographic backend required")
        source = check_path(backends[0], file=True)
        destination = target / "site" / source.name
        with destination.open("xb") as stream:
            stream.write(source.read_bytes())
        if _digest(source) != _digest(destination):
            raise ValueError("Maintenance backend changed")
    return target / "python/python.exe", target / "site"


def launch_uninstaller(root, site, parent, *, remove_data=False):
    _read_receipt(root)
    parent = Path(parent).absolute()
    # Never use the installed interpreter after it begins being removed.
    target = Path(tempfile.mkdtemp(prefix="GAM-uninstall-"))
    executable, worker_site = build_worker(root, site, target)
    code = ("import sys,runpy; sys.path.insert(0,sys.argv.pop(1)); "
            "runpy.run_module('game_archive_manager.core.maintenance_worker',run_name='__main__')")
    args = [str(executable), "-I", "-S", "-B", "-c", code, str(worker_site),
            "--root", str(root), "--data-parent", str(parent), "--wait-pid", str(os.getppid())]
    if remove_data:
        args.append("--remove-data")
    subprocess.Popen(args, cwd=target, close_fds=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def launch_update(root, site, payload, *, edition, manifest_sha):
    """Start independently after the current workspace and native launcher exit."""
    root, site, payload = check_path(root), check_path(site), check_path(payload, file=True)
    from .release_channel import BUNDLED_CHANNELS
    if edition not in BUNDLED_CHANNELS:
        raise ValueError("No bundled release trust configured")
    verify_payload(root, manifest_sha)
    target = root / ("GAM-update-worker-" + __import__("uuid").uuid4().hex)
    target.mkdir()
    executable, worker_site = build_update_worker(root, site, target)
    code = ("import sys,runpy; sys.path.insert(0,sys.argv.pop(1)); "
            "runpy.run_module('game_archive_manager.core.maintenance_worker',run_name='__main__')")
    with (target / "Recover-GAM.cmd").open("x", encoding="ascii", newline="\r\n") as recovery:
        recovery.write('@echo off\n"%~dp0python\\python.exe" -I -S -B -c "' + code
                       + '" "%~dp0site" --recover\n')
    files, directories = _worker_inventory(target)
    _write_new(target/"worker.json",{"format":1,"files":files,"directories":sorted(directories)})
    args = [str(executable), "-I", "-S", "-B", "-c", code, str(worker_site),
            "--root", str(root), "--wait-pid", str(os.getppid()),
            "--update-payload", str(payload), "--edition", edition, "--manifest-sha", manifest_sha]
    subprocess.Popen(args, cwd=target, close_fds=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _worker_inventory(worker):
    files={}
    directories=set()
    for name in ("python","site"):
        top=check_path(worker/name)
        directories.add(name)
        for directory,subdirs,names in os.walk(top,followlinks=False):
            parent=check_path(directory)
            for child in subdirs:
                directories.add(check_path(parent/child).relative_to(worker).as_posix())
            for child in names:
                path=check_path(parent/child,file=True)
                files[path.relative_to(worker).as_posix()]=_digest(path)
    recovery=check_path(worker/"Recover-GAM.cmd",file=True)
    files[recovery.name]=_digest(recovery)
    return files,directories


def _complete_worker(worker):
    receipt=check_path(worker/"worker.json",file=True)
    if receipt.stat().st_size>4*1024**2:
        raise ValueError("Maintenance worker receipt exceeds bounds")
    _write_new(worker/"completed.json",{"format":1,"receipt_sha256":_digest(receipt)})


def cleanup_completed_workers(root):
    """Retire completed detached update helpers; never erase failed evidence."""
    from uuid import uuid4
    root=check_path(root)
    if (root/"GAM-maintenance").exists() or (root/"GAM-maintenance").is_symlink():
        return
    for worker in root.glob("GAM-update-worker-*"):
        if not re.fullmatch(r"GAM-update-worker-[0-9a-f]{32}",worker.name):
            continue
        try:
            check_path(worker)
            if not (worker/"completed.json").exists():
                continue
            if {p.name for p in worker.iterdir()}!={"python","site","Recover-GAM.cmd","worker.json","completed.json"}:
                continue
            receipt=check_path(worker/"worker.json",file=True)
            marker=check_path(worker/"completed.json",file=True)
            if receipt.stat().st_size>4*1024**2 or marker.stat().st_size>4096:
                continue
            if marker.read_bytes()!=canonical({"format":1,"receipt_sha256":_digest(receipt)}):
                continue
            value=json.loads(receipt.read_bytes())
            files,dirs=_worker_inventory(worker)
            if value!={"format":1,"files":files,"directories":sorted(dirs)}:
                continue
            retired=root/("GAM-worker-retired-"+uuid4().hex)
            worker.rename(retired)
            for name,digest in files.items():
                path=retired/name
                if _digest(path)!=digest:
                    raise ValueError("Retired worker file changed")
                path.unlink()
            for name in sorted(dirs,key=lambda path:(path.count("/"),path),reverse=True):
                check_path(retired/name).rmdir()
            check_path(retired/"completed.json",file=True).unlink()
            check_path(retired/"worker.json",file=True).unlink()
            retired.rmdir()
        except (OSError,ValueError,TypeError):
            # Still running, tampered, or interrupted evidence is preserved.
            continue


def build_update_worker(root, site, target):
    return build_worker(root, site, target, include_update=True)


def _apply_and_relaunch(root, payload, edition, manifest_sha):
    from .release_channel import BUNDLED_CHANNELS
    from .package_maintenance import apply_signed_update, rollback_package_update, finalize_package_update, retire_rolled_back_update
    from .. import __version__
    channel = BUNDLED_CHANNELS.get(edition)
    if channel is None:
        raise ValueError("Release trust not provisioned")
    from .signed_updates import verify_release, cleanup_verified_stage
    launcher = [str(root / "GAM.exe")]
    transaction = root / "GAM-maintenance"
    # Record the exact trusted launcher and bootstrap before maintenance, so a
    # failed preflight can reopen only the still-verified prior installation.
    prior = {name: _digest(root / name) for name in ("GAM.exe", "Launch-GAM.py")}
    if transaction.exists() or transaction.is_symlink():
        raise ValueError("Prior maintenance transaction requires inspection")
    trust=dict(public_key=channel.public_key,current=__version__,edition=edition,permits=channel.permits_asset)
    try:
        metadata=check_path(payload.parent/"release.json",file=True)
        signature=check_path(payload.parent/"release.sig",file=True)
        if metadata.stat().st_size>16*1024 or signature.stat().st_size!=64:
            raise ValueError("Invalid update metadata bounds")
        release=verify_release(metadata.read_bytes(),signature.read_bytes(),**trust)
        apply_signed_update(root,manifest_sha,payload,confirmed=True,**trust)
    except Exception as error:
        # A failed validation may leave only staged evidence, or a completed
        # rollback. Never reopen across an unknown or incomplete transaction.
        if (transaction / "restored.json").is_file():
            retire_rolled_back_update(root, confirmed=True)
        if transaction.exists() or transaction.is_symlink():
            raise
        verify_payload(root, manifest_sha, expected_edition=edition)
        if any(_digest(root / name) != digest for name, digest in prior.items()):
            raise ValueError("Previous launcher changed; maintenance evidence retained") from error
        try:
            subprocess.Popen(launcher, cwd=root)
        except OSError as exc:
            raise RuntimeError("Update rejected; previous package retained, reopen GAM manually") from exc
        raise RuntimeError("Update rejected; previous package retained and reopened: " + str(error)) from error

    def restore_and_reopen(reason):
        rollback_package_update(root, confirmed=True)
        retire_rolled_back_update(root, confirmed=True)
        try:
            subprocess.Popen(launcher, cwd=root)
        except OSError as exc:
            raise RuntimeError(reason + "; previous package restored, reopen GAM manually") from exc
        raise RuntimeError(reason + "; previous package restored")

    try:
        child = subprocess.Popen(launcher, cwd=root)
    except OSError:
        restore_and_reopen("Updated launcher could not start")
    marker = root / "GAM-maintenance/ready.json"
    deadline = monotonic() + 300
    while not marker.exists():
        if child.poll() is not None:
            restore_and_reopen("Updated workspace failed to open")
        if monotonic() >= deadline:
            raise RuntimeError("Updated workspace has not confirmed readiness; rollback evidence retained")
        sleep(0.5)
    # A completed workspace retains its rollback copy until it next closes.
    code = child.wait()
    if code != 0:
        restore_and_reopen("Updated workspace exited with an error")
    finalize_package_update(root, confirmed_success=True)
    cleanup_verified_stage(payload,release,confirmed=True,**trust)
    try:
        payload.parent.parent.rmdir()
    except OSError:
        pass


def _wait_for_launcher(pid):
    if os.name != "nt" or pid <= 0:
        raise ValueError("Expected native Windows launcher process")
    from ctypes import wintypes
    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x00100000, False, pid)
    if not handle:
        # ERROR_INVALID_PARAMETER means the parent already exited.
        if kernel.GetLastError() != 87:
            raise OSError("Cannot establish native launcher exit")
        return
    try:
        if kernel.WaitForSingleObject(handle, 60000) != 0:
            raise RuntimeError("Close GAM before removing the application")
    finally:
        kernel.CloseHandle(handle)


def _uninstall_registered_standard(root, data_parent, *, remove_data=False, programs=None):
    from .windows_registration import preflight_standard_unregistration, unregister_standard
    root = check_path(root)
    # Hold the runtime lease from validation through data removal, file
    # removal and unregistration. A second launcher cannot open a workspace
    # midway through the already confirmed uninstall.
    with package_use_lock(root):
        files, dirs = _plan_standard_application_removal(root)
        preflight_standard_unregistration(root, programs=programs)
        if remove_data and ((data_parent / "GAM-data").exists() or (data_parent / "GAM-data").is_symlink()):
            remove_standard_data(data_parent, confirmed=True, confirm_data_loss=True)
        retained = _remove_standard_application_locked(root, files, dirs)
        unregister_standard(root, programs=programs)
    finish_standard_removal(root)
    return retained


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path)
    parser.add_argument("--data-parent", type=Path)
    parser.add_argument("--wait-pid", type=int)
    parser.add_argument("--recover", action="store_true")
    parser.add_argument("--remove-data", action="store_true")
    parser.add_argument("--update-payload", type=Path)
    parser.add_argument("--edition", choices=("standard", "portable"))
    parser.add_argument("--manifest-sha")
    args = parser.parse_args(argv)
    try:
        if args.recover:
            worker = check_path(Path(sys.executable).parent.parent)
            if not worker.name.startswith("GAM-update-worker-"):
                raise ValueError("Recovery must run from the independent update worker")
            root = check_path(worker.parent)
            from .package_maintenance import recover_package_update
            outcome = recover_package_update(root, confirmed=True)
            ctypes.windll.user32.MessageBoxW(None, outcome, "Game Archive Manager", 0x40)
            return 0
        if args.wait_pid is None or args.root is None:
            raise ValueError("Exact parent launcher and package required")
        _wait_for_launcher(args.wait_pid)
        root = check_path(args.root)
        if args.update_payload is not None:
            if args.edition is None or args.manifest_sha is None or args.remove_data:
                raise ValueError("Incomplete authorized update request")
            _apply_and_relaunch(root, args.update_payload, args.edition, args.manifest_sha)
            _complete_worker(check_path(Path(sys.executable).parent.parent))
            return 0
        if args.data_parent is None:
            raise ValueError("Standard uninstaller requires exact application data parent")
        retained = _uninstall_registered_standard(root, args.data_parent, remove_data=args.remove_data)
        message = "Game Archive Manager application removed. Your game collection was not removed."
        if not args.remove_data:
            message += "\nApplication data was retained."
        if retained:
            message += "\nOther installation-folder contents were retained."
        ctypes.windll.user32.MessageBoxW(None, message, "Game Archive Manager", 0x40)
    except Exception as exc:
        ctypes.windll.user32.MessageBoxW(None, "Maintenance stopped safely: " + str(exc),
                                        "Game Archive Manager", 0x10)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
