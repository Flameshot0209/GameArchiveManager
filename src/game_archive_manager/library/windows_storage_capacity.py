"""Explicit, read-only Windows capacity observation for selected volume roots.

GetDiskFreeSpaceExW returns separate caller-available and volume-free 64-bit
counts (Microsoft Learn, fileapi.h). Query the approved volume GUID path rather
than a mutable drive letter. Root identity is checked before and after the query;
this is transient evidence, not an atomic lock, allocation or write guarantee.
No enumeration, directory listing, archive reads, or automatic startup hook.
"""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as wt
from contextlib import contextmanager
import sys

from .drive_identity import DriveRegistryView, normalize_drive_root, normalize_volume_id
from .storage_reservation import CapacityScope, CapacityReading, _observe
from .windows_volume_provider import _Win32VolumeApi


class _NativeCapacityApi:
    def __init__(self, kernel=None, last_error=None):
        if kernel is None:
            if sys.platform != "win32":
                raise OSError("Native capacity observation requires Windows.")
            kernel = ct.WinDLL("kernel32", use_last_error=True)
        self._error_code = last_error if last_error is not None else ct.get_last_error
        bind = _Win32VolumeApi._bind
        self._root = bind(kernel, "GetVolumeNameForVolumeMountPointW", wt.BOOL,
                          wt.LPCWSTR, wt.LPWSTR, wt.DWORD)
        pbytes = ct.POINTER(ct.c_uint64)
        self._free = bind(kernel, "GetDiskFreeSpaceExW", wt.BOOL,
                          wt.LPCWSTR, pbytes, pbytes, pbytes)
        self._get_mode = bind(kernel, "GetThreadErrorMode", wt.DWORD)
        self._set_mode = bind(kernel, "SetThreadErrorMode", wt.BOOL, wt.DWORD, ct.POINTER(wt.DWORD))

    def _error(self, operation):
        code = self._error_code()
        return OSError(code, f"{operation} failed (Windows error {code})")

    @contextmanager
    def quiet_errors(self):
        previous = self._get_mode()
        if not self._set_mode(previous | 1, None):
            raise self._error("SetThreadErrorMode")
        try:
            yield
        finally:
            if not self._set_mode(previous, None):
                raise self._error("Restore thread error mode")

    def root_volume_id(self, root):
        root = normalize_drive_root(root)
        buffer = ct.create_unicode_buffer(1024)
        if not self._root(root, buffer, len(buffer)):
            raise self._error("GetVolumeNameForVolumeMountPointW")
        # Native output must be a full GUID path, not merely a UUID.
        value = buffer.value
        if not value.lower().startswith("\\\\?\\volume{") or not value.endswith("}\\"):
            raise ValueError("Native root returned an invalid volume GUID path.")
        return normalize_volume_id(value)

    def capacity(self, volume_id):
        path = "\\\\?\\Volume{" + normalize_volume_id(volume_id) + "}\\"
        available = ct.c_uint64()
        free = ct.c_uint64()
        if not self._free(path, ct.byref(available), None, ct.byref(free)):
            raise self._error("GetDiskFreeSpaceExW")
        return CapacityReading(available.value, free.value)


def _scopes(view, scopes):
    if type(view) is not DriveRegistryView:
        raise ValueError("Exact volume view required.")
    if not isinstance(scopes, tuple) or not scopes or any(type(s) is not CapacityScope for s in scopes):
        raise ValueError("Nonempty explicit capacity scope tuple required.")
    if len({s.root for s in scopes}) != len(scopes) or len({s.volume_id for s in scopes}) != len(scopes):
        raise ValueError("One explicit root per distinct volume required.")
    return {s.root: s for s in scopes}


class _ScopedWindowsCapacityProvider:
    """Scoped adapter implements the ledger's CapacityProvider contract.

    No native calls at construction. Incomplete or mismatched supplied view
    prevents access even when methods are invoked directly. The injected API is
    trusted fixture data; the public factory creates only the native adapter.
    """
    def __init__(self, view, scopes, api_factory):
        self._view = view
        self._scopes = _scopes(view, scopes)
        self._factory = api_factory

    def _scope(self, root):
        # Exact canonical approved root; aliases must be deliberately scoped.
        if root not in self._scopes:
            raise PermissionError("Root is outside the authorized capacity scopes.")
        scope = self._scopes[root]
        if not self._view.snapshot.complete:
            raise ValueError("Complete current volume evidence required.")
        if not any(v.volume_id == scope.volume_id and root in v.drive_roots
                   for v in self._view.snapshot.observations):
            raise ValueError("Root is not current for the authorized volume.")
        return scope

    def root_volume_id(self, root):
        self._scope(root)
        api = self._factory()
        with api.quiet_errors():
            return api.root_volume_id(root)

    def capacity(self, root):
        scope = self._scope(root)
        api = self._factory()
        with api.quiet_errors():
            if api.root_volume_id(root) != scope.volume_id:
                raise ValueError("Volume identity changed before native capacity query.")
            reading = api.capacity(scope.volume_id)
            if api.root_volume_id(root) != scope.volume_id:
                raise ValueError("Volume identity changed during native capacity query.")
            if type(reading) is not CapacityReading:
                raise ValueError("Invalid native capacity reading.")
            return reading


def windows_capacity_provider(view, scopes, *, native_capacity_authorized=False):
    """Explicit opt-in provider for the given roots only, no immediate probing."""
    if native_capacity_authorized is not True:
        raise PermissionError("Explicit native capacity observation authorization required.")
    return _ScopedWindowsCapacityProvider(view, scopes, _NativeCapacityApi)


def observe_windows_capacity(view, scopes, *, native_capacity_authorized=False):
    """Read-only scoped samples for inspection; unavailable evidence is explicit."""
    provider = windows_capacity_provider(view, scopes,
                                         native_capacity_authorized=native_capacity_authorized)
    return tuple(_observe(view, scope, provider) for scope in scopes)
