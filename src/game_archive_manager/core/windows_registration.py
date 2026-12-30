"""Per-user Windows installation registration; no administrative privileges."""
from __future__ import annotations

import base64
from contextlib import contextmanager
import ctypes
import os
from pathlib import Path
import subprocess

from .portable_bootstrap import check_path
from .standard_installation import _read_receipt

_KEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\GameArchiveManager"
_NAME = "Game Archive Manager"
_LINKS = ("Game Archive Manager.lnk", "Uninstall Game Archive Manager.lnk")


def _programs():
    if os.name != "nt":
        raise RuntimeError("Windows Start menu is unavailable")
    path = ctypes.create_unicode_buffer(32768)
    if ctypes.windll.shell32.SHGetFolderPathW(None, 2, None, 0, path) != 0:
        raise OSError("Windows Programs folder unavailable")
    return check_path(path.value)


def _powershell(script, **values):
    exe = Path(os.environ["WINDIR"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    result = subprocess.run([str(exe), "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                            env=dict(os.environ, **values), capture_output=True, text=True, timeout=30,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if result.returncode:
        raise RuntimeError("Start menu shortcut operation failed: " + result.stderr.strip())
    return result.stdout.strip()


def _shortcut(path, target, args):
    if path.exists() or path.is_symlink():
        raise ValueError("An existing Start menu shortcut will not be overwritten")
    _powershell('$ErrorActionPreference="Stop"; $w=New-Object -ComObject WScript.Shell; '
                '$s=$w.CreateShortcut($env:GAM_LINK); $s.TargetPath=$env:GAM_TARGET; '
                '$s.Arguments=$env:GAM_ARGUMENTS; $s.WorkingDirectory=[IO.Path]::GetDirectoryName($env:GAM_TARGET); '
                '$s.IconLocation=$env:GAM_TARGET+",0"; $s.Save()',
                GAM_LINK=str(path), GAM_TARGET=str(target), GAM_ARGUMENTS=args)
    check_path(path, file=True)


def _shortcut_matches(path, target, args):
    check_path(path, file=True)
    return _powershell('$ErrorActionPreference="Stop"; $w=New-Object -ComObject WScript.Shell; '
                       '$s=$w.CreateShortcut($env:GAM_LINK); if (($s.TargetPath -ieq $env:GAM_TARGET) '
                       '-and ($s.Arguments -ceq $env:GAM_ARGUMENTS)) { "MATCH" }',
                       GAM_LINK=str(path), GAM_TARGET=str(target), GAM_ARGUMENTS=args) == "MATCH"


def _registration_available(programs=None):
    import winreg
    programs = _programs() if programs is None else check_path(programs)
    folder = programs / _NAME
    if folder.exists() or folder.is_symlink():
        raise ValueError("Existing Start menu folder requires inspection")
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY):
            raise ValueError("An existing GAM installation entry requires inspection")
    except FileNotFoundError:
        pass
    return programs


def _registration_values(root, target, version):
    import winreg
    return {**{name: (value, winreg.REG_SZ) for name, value in {
        "DisplayName": _NAME, "DisplayVersion": version,
        "InstallLocation": str(root), "DisplayIcon": str(target)+",0",
        "UninstallString": f'"{target}" --uninstall', "Publisher": _NAME}.items()},
        "NoModify": (1, winreg.REG_DWORD), "NoRepair": (1, winreg.REG_DWORD)}


def _shortcut_plan(folder, target):
    paths = []
    if folder.exists() or folder.is_symlink():
        check_path(folder)
        for name, args in zip(_LINKS, ("", "--uninstall")):
            path = folder / name
            if path.exists() or path.is_symlink():
                if not _shortcut_matches(path, target, args):
                    raise ValueError("Unknown shortcut retained")
                paths.append((path, args))
    return paths


def _delete_shortcuts(folder, target, paths):
    for path, args in paths:
        if not _shortcut_matches(path, target, args):
            raise ValueError("Shortcut changed during removal")
        path.unlink()
    if folder.exists() and not any(folder.iterdir()):
        folder.rmdir()


@contextmanager
def _new_registration_key():
    """Atomically refuse an existing registry key, including a racing creator."""
    import winreg
    from ctypes import wintypes
    create = ctypes.WinDLL("advapi32", use_last_error=True).RegCreateKeyExW
    create.argtypes = (wintypes.HKEY, wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPWSTR,
                       wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                       ctypes.POINTER(wintypes.HKEY), ctypes.POINTER(wintypes.DWORD))
    create.restype = wintypes.LONG
    key, disposition = wintypes.HKEY(), wintypes.DWORD()
    # Windows predefined HKEY values are signed LONGs extended to pointer size.
    hive = wintypes.HKEY(ctypes.c_int32(int(winreg.HKEY_CURRENT_USER)).value)
    result = create(hive, _KEY, 0, None, 0, winreg.KEY_WRITE, None,
                    ctypes.byref(key), ctypes.byref(disposition))
    if result:
        raise ctypes.WinError(result)
    try:
        if disposition.value != 1:  # REG_CREATED_NEW_KEY
            raise ValueError("An existing GAM installation entry requires inspection")
        yield key.value
    finally:
        winreg.CloseKey(key.value)


def register_standard(root, version, *, confirmed=False, programs=None):
    if confirmed is not True:
        raise PermissionError("Explicit per-user registration confirmation required")
    import winreg
    root = check_path(root)
    _read_receipt(root)
    target = check_path(root / "GAM.exe", file=True)
    programs = _registration_available(programs)
    folder = programs / _NAME
    expected = _registration_values(root, target, version)
    folder.mkdir()
    created_key = False
    try:
        _shortcut(folder / _LINKS[0], target, "")
        _shortcut(folder / _LINKS[1], target, "--uninstall")
        with _new_registration_key() as key:
            created_key = True
            for name, (value, kind) in expected.items():
                winreg.SetValueEx(key, name, 0, kind, value)
    except Exception:
        # Undo only the exact entries created by this invocation. Unknown
        # or concurrently changed evidence is never overwritten or removed.
        try:
            paths = _shortcut_plan(folder, target)
            if created_key:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY) as key:
                    subkeys, count, _ = winreg.QueryInfoKey(key)
                    values = {name: (value, kind) for name, value, kind in
                              (winreg.EnumValue(key, i) for i in range(count))}
                    if subkeys or any(expected.get(name) != value for name, value in values.items()):
                        raise ValueError("Unexpected registration evidence retained")
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, _KEY)
            _delete_shortcuts(folder, target, paths)
        except Exception as rollback_error:
            raise RuntimeError("Incomplete registration; installed package and remaining evidence retained") from rollback_error
        raise


def install_registered_standard(source, target, manifest_sha, version, *, confirmed=False, programs=None):
    """Install with registration preflight and exact rollback of a failed registration."""
    if confirmed is not True:
        raise PermissionError("Explicit installation confirmation required")
    from .standard_installation import install_standard_package, uninstall_standard_application, finish_standard_removal
    programs = _registration_available(programs)
    receipt = install_standard_package(source, target, manifest_sha, confirmed=True)
    try:
        register_standard(target, version, confirmed=True, programs=programs)
    except Exception:
        # If registration is provably absent, undo only this new installation.
        # Otherwise preserve the verified payload for repair/inspection.
        try:
            _registration_available(programs)
        except (OSError, ValueError):
            raise RuntimeError("Registration incomplete; verified installation retained for inspection")
        uninstall_standard_application(target, confirmed=True)
        finish_standard_removal(target)
        raise
    return receipt


def refresh_standard_version(root, version, *, confirmed=False):
    """Refresh only the existing installation entry after a verified upgrade.

    Missing or foreign registry entries are not adopted or overwritten.
    """
    if confirmed is not True:
        raise PermissionError("Explicit verified update registration required")
    import winreg
    from .portable_bootstrap import runtime_version
    root = check_path(root)
    _read_receipt(root)
    if runtime_version(root / "app/site") != version:
        raise ValueError("Windows registration version differs from installed runtime")
    target = check_path(root / "GAM.exe", file=True)
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY, 0,
                            winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as key:
            if (winreg.QueryValueEx(key, "InstallLocation")[0] != str(root)
                    or winreg.QueryValueEx(key, "UninstallString")[0] != f'"{target}" --uninstall'
                    or winreg.QueryValueEx(key, "DisplayName")[0] != _NAME):
                return False
            winreg.SetValueEx(key, "DisplayVersion", 0, winreg.REG_SZ, version)
            return True
    except FileNotFoundError:
        return False


def preflight_standard_unregistration(root, *, programs=None):
    """Validate every registration and shortcut before any destructive action."""
    import winreg
    root = check_path(root)
    _read_receipt(root)
    target = root / "GAM.exe"
    programs = _programs() if programs is None else check_path(programs)
    folder = programs / _NAME
    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _KEY)
    except FileNotFoundError:
        registered = False
    else:
        with key:
            try:
                owned = (winreg.QueryValueEx(key, "InstallLocation")[0] == str(root)
                         and winreg.QueryValueEx(key, "UninstallString")[0] == f'"{target}" --uninstall'
                         and winreg.QueryValueEx(key, "DisplayName")[0] == _NAME)
            except FileNotFoundError:
                owned = False
            if not owned or winreg.QueryInfoKey(key)[0]:
                raise ValueError("Windows entry belongs to another installation or is unfamiliar")
        registered = True
    return folder, target, _shortcut_plan(folder, target), registered


def unregister_standard(root, *, programs=None):
    """Remove only entries whose stored target agrees with the exact install."""
    import winreg
    folder, target, paths, registered = preflight_standard_unregistration(root, programs=programs)
    _delete_shortcuts(folder, target, paths)
    if registered:
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, _KEY)
