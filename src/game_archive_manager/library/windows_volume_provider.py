"""Explicit Windows volume metadata collection; no archive file access.

Native contracts: Microsoft Learn FindFirstVolumeW/FindNextVolumeW,
FindVolumeClose, GetVolumePathNamesForVolumeNameW (MULTI_SZ and MORE_DATA),
GetVolumeNameForVolumeMountPointW, GetVolumeInformationW and SetThreadErrorMode.
No automatic startup invocation or persistence. The result is a non-atomic
observation, not proof of current file availability or physical disk identity.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes as wt
from dataclasses import dataclass
import sys
from typing import Protocol

from .drive_identity import (
    VolumeObservation, VolumeSnapshot, normalize_drive_root, normalize_relative_path,
    normalize_volume_id,
)

_ERROR_NO_MORE_FILES = 18
_ERROR_MORE_DATA = 234
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_MAX_MOUNT_BUFFER = 1_048_576
_SEM_FAILCRITICALERRORS = 1


class VolumeApi(Protocol):
    def volume_names(self): ...
    def mount_paths(self, name: str) -> tuple[str, ...]: ...
    def root_volume_name(self, root: str) -> str: ...
    def label(self, name: str) -> str: ...


@dataclass(frozen=True)
class DetectionIssue:
    phase: str
    volume_id: str | None
    message: str


@dataclass(frozen=True)
class VolumeDetection:
    snapshot: VolumeSnapshot
    issues: tuple[DetectionIssue, ...]
    unsupported_mounts: tuple[tuple[str, str], ...]


def collect_volume_snapshot(api: VolumeApi) -> VolumeDetection:
    """Read injected metadata; errors prevent absence from becoming offline.

    Folder mounts are recorded separately, never treated as drive roots.
    Conflicting GUID/letter observations invalidate the entire candidate set.
    A failed per-volume read is omitted rather than inventing roots or labels.
    """
    observations = []
    issues = []
    unsupported = []
    ids = set()
    root_owners = {}
    conflict = False
    try:
        for name in api.volume_names():
            vid = None
            try:
                vid = normalize_volume_id(name)
                if vid in ids:
                    conflict = True
                    raise ValueError("Repeated volume GUID in enumeration.")
                ids.add(vid)
                paths = api.mount_paths(name)
                if not isinstance(paths, tuple):
                    raise ValueError("Mount paths must be a tuple.")
                roots = []
                for path in paths:
                    if not isinstance(path, str) or not path or "\x00" in path:
                        raise ValueError("Invalid mount path returned by provider.")
                    try:
                        root = normalize_drive_root(path)
                    except ValueError:
                        # The drive model cannot bind through mounted folders.
                        if len(path) < 5 or not path.endswith("\\"):
                            raise ValueError("Invalid or unsupported non-folder mount path.")
                        normalize_drive_root(path[:3])
                        normalize_relative_path(path[3:-1])
                        unsupported.append((vid, path))
                        continue
                    if root in root_owners:
                        conflict = True
                        raise ValueError("Repeated or conflicting drive-root observation.")
                    root_owners[root] = vid
                    if normalize_volume_id(api.root_volume_name(root)) != vid:
                        conflict = True
                        raise ValueError("Drive root changed identity during observation.")
                    roots.append(root)
                observations.append(VolumeObservation(vid, tuple(roots), api.label(name)))
            except (OSError, ValueError) as exc:
                issues.append(DetectionIssue("volume", vid, str(exc)))
    except (OSError, ValueError) as exc:
        issues.append(DetectionIssue("enumeration", None, str(exc)))
    if conflict:
        observations = []
    return VolumeDetection(
        VolumeSnapshot(tuple(sorted(observations, key=lambda row: row.volume_id)), not issues),
        tuple(issues), tuple(sorted(set(unsupported))),
    )


class _Win32VolumeApi:
    """ctypes adapter, with injectable native functions for synthetic tests."""

    def __init__(self, kernel=None, last_error=None):
        if kernel is None:
            if sys.platform != "win32":
                raise OSError("Windows volume detection requires Windows.")
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._last_error = last_error if last_error is not None else ctypes.get_last_error
        pdword = ctypes.POINTER(wt.DWORD)
        self._first = self._bind(kernel, "FindFirstVolumeW", wt.HANDLE, wt.LPWSTR, wt.DWORD)
        self._next = self._bind(kernel, "FindNextVolumeW", wt.BOOL, wt.HANDLE, wt.LPWSTR, wt.DWORD)
        self._close = self._bind(kernel, "FindVolumeClose", wt.BOOL, wt.HANDLE)
        self._mounts = self._bind(kernel, "GetVolumePathNamesForVolumeNameW", wt.BOOL,
                                  wt.LPCWSTR, wt.LPWSTR, wt.DWORD, pdword)
        self._root_name = self._bind(kernel, "GetVolumeNameForVolumeMountPointW", wt.BOOL,
                                     wt.LPCWSTR, wt.LPWSTR, wt.DWORD)
        self._info = self._bind(kernel, "GetVolumeInformationW", wt.BOOL,
                                wt.LPCWSTR, wt.LPWSTR, wt.DWORD, pdword, pdword, pdword,
                                wt.LPWSTR, wt.DWORD)
        self._get_error_mode = self._bind(kernel, "GetThreadErrorMode", wt.DWORD)
        self._set_error_mode = self._bind(kernel, "SetThreadErrorMode", wt.BOOL, wt.DWORD, pdword)

    @staticmethod
    def _bind(kernel, name, result, *args):
        function = getattr(kernel, name)
        function.restype = result
        function.argtypes = args
        return function

    def _error(self, operation, code=None):
        code = self._last_error() if code is None else code
        return OSError(code, f"{operation} failed (Windows error {code})")

    def volume_names(self):
        buffer = ctypes.create_unicode_buffer(1024)
        handle = self._first(buffer, len(buffer))
        if handle in (None, 0, _INVALID_HANDLE):
            raise self._error("FindFirstVolumeW")
        try:
            yield buffer.value
            while True:
                if not self._next(handle, buffer, len(buffer)):
                    code = self._last_error()
                    if code == _ERROR_NO_MORE_FILES:
                        break
                    raise self._error("FindNextVolumeW", code)
                yield buffer.value
        finally:
            if not self._close(handle):
                raise self._error("FindVolumeClose")

    def mount_paths(self, name):
        size = 256
        # Bounded growth: inconsistent or implausible lengths are errors.
        for _ in range(8):
            buffer = ctypes.create_unicode_buffer(size)
            required = wt.DWORD()
            if self._mounts(name, buffer, size, ctypes.byref(required)):
                length = required.value
                if not 1 <= length <= size:
                    raise ValueError("Invalid MULTI_SZ length.")
                data = buffer[:length]
                if not data.endswith("\x00") or (length > 1 and not data.endswith("\x00\x00")):
                    raise ValueError("Unterminated mount-path MULTI_SZ.")
                entries = data.rstrip("\x00").split("\x00") if data.rstrip("\x00") else []
                if any(not entry for entry in entries):
                    raise ValueError("Empty entry inside mount-path MULTI_SZ.")
                return tuple(entries)
            code = self._last_error()
            if code != _ERROR_MORE_DATA:
                raise self._error("GetVolumePathNamesForVolumeNameW", code)
            if not size < required.value <= _MAX_MOUNT_BUFFER:
                raise ValueError("Invalid required mount-path buffer length.")
            size = required.value
        raise ValueError("Mount-path buffer changed repeatedly.")

    def root_volume_name(self, root):
        buffer = ctypes.create_unicode_buffer(1024)
        if not self._root_name(root, buffer, len(buffer)):
            raise self._error("GetVolumeNameForVolumeMountPointW")
        return buffer.value

    def label(self, name):
        buffer = ctypes.create_unicode_buffer(261)
        previous = self._get_error_mode()
        # Avoid a system critical-error dialog when removable media is absent.
        if not self._set_error_mode(previous | _SEM_FAILCRITICALERRORS, None):
            raise self._error("SetThreadErrorMode")
        try:
            if not self._info(name, buffer, len(buffer), None, None, None, None, 0):
                raise self._error("GetVolumeInformationW")
            return buffer.value
        finally:
            if not self._set_error_mode(previous, None):
                raise self._error("Restore thread error mode")


def detect_windows_volumes(*, authorized: bool = False) -> VolumeDetection:
    """Opt-in native metadata read; no automatic caller or archive scanning."""
    if authorized is not True:
        raise PermissionError("Explicit authorization for live volume metadata is required.")
    return collect_volume_snapshot(_Win32VolumeApi())
