"""Explicit Windows handle metadata inspection, not a content reader or scanner.

Retains and rechecks ancestors while opening exact volume-GUID paths. Absolute
Win32 opens are not an atomic security sandbox; results are transient evidence.
Unsupported filesystems, aliases, links and access errors fail closed.
"""
from __future__ import annotations
import ctypes as ct
from ctypes import wintypes as wt
import sys

from .archive_path_evidence import (
    ExactPathAuthorization, PathMetadata, _canonical_path, _component_paths,
    validate_archive_path,
)
from .drive_identity import ArchiveLocation, DriveRegistryView, normalize_volume_id
from .windows_volume_provider import _Win32VolumeApi

_INVALID = ct.c_void_p(-1).value
_READ_ATTRIBUTES = 0x80
_SHARE_READ = 1
_OPEN_EXISTING = 3
_FLAGS = 0x02000000 | 0x00200000  # backup semantics, open reparse point
_DIRECTORY = 0x10
_REPARSE = 0x400


class _Id(ct.Structure):
    _fields_ = [("serial", ct.c_uint64), ("identifier", ct.c_ubyte * 16)]


class _Basic(ct.Structure):
    _fields_ = [("creation", ct.c_int64), ("access", ct.c_int64),
                ("write", ct.c_int64), ("change", ct.c_int64), ("attributes", ct.c_uint32)]


class _Standard(ct.Structure):
    _fields_ = [("allocation", ct.c_int64), ("end", ct.c_int64), ("links", ct.c_uint32),
                ("delete_pending", ct.c_ubyte), ("directory", ct.c_ubyte)]


class _Tag(ct.Structure):
    _fields_ = [("attributes", ct.c_uint32), ("tag", ct.c_uint32)]


def _guid_path_parts(path):
    if not isinstance(path, str) or not path.lower().startswith("\\\\?\\volume{"):
        raise ValueError("Handle did not resolve to a volume GUID path.")
    end = path.find("}\\")
    if end != 47:
        raise ValueError("Malformed handle volume GUID path.")
    return normalize_volume_id(path[:end + 2]), path[end + 2:]


class _NativeHandleApi:
    def __init__(self, kernel=None, last_error=None):
        if kernel is None:
            if sys.platform != "win32":
                raise OSError("Native path metadata requires Windows.")
            kernel = ct.WinDLL("kernel32", use_last_error=True)
        self._error_code = last_error if last_error is not None else ct.get_last_error
        bind = _Win32VolumeApi._bind
        self._open = bind(kernel, "CreateFileW", wt.HANDLE, wt.LPCWSTR, wt.DWORD,
                          wt.DWORD, ct.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE)
        self._close = bind(kernel, "CloseHandle", wt.BOOL, wt.HANDLE)
        self._type = bind(kernel, "GetFileType", wt.DWORD, wt.HANDLE)
        self._info = bind(kernel, "GetFileInformationByHandleEx", wt.BOOL,
                          wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD)
        self._final = bind(kernel, "GetFinalPathNameByHandleW", wt.DWORD,
                           wt.HANDLE, wt.LPWSTR, wt.DWORD, wt.DWORD)
        self._root = bind(kernel, "GetVolumeNameForVolumeMountPointW", wt.BOOL,
                          wt.LPCWSTR, wt.LPWSTR, wt.DWORD)
        self._get_mode = bind(kernel, "GetThreadErrorMode", wt.DWORD)
        self._set_mode = bind(kernel, "SetThreadErrorMode", wt.BOOL, wt.DWORD, ct.POINTER(wt.DWORD))

    def _error(self, operation):
        code = self._error_code()
        return OSError(code, f"{operation} failed (Windows error {code})")

    def begin(self):
        previous = self._get_mode()
        if not self._set_mode(previous | 1, None):
            raise self._error("SetThreadErrorMode")
        return previous

    def end(self, previous):
        if not self._set_mode(previous, None):
            raise self._error("Restore thread error mode")

    def root_volume_id(self, root):
        buf = ct.create_unicode_buffer(1024)
        if not self._root(root, buf, len(buf)):
            raise self._error("GetVolumeNameForVolumeMountPointW")
        return normalize_volume_id(buf.value)

    def open_component(self, path):
        handle = self._open(path, _READ_ATTRIBUTES, _SHARE_READ, None, _OPEN_EXISTING, _FLAGS, None)
        if handle in (None, 0, _INVALID):
            raise self._error("CreateFileW")
        return handle

    def close_component(self, handle):
        if not self._close(handle):
            raise self._error("CloseHandle")

    def _query(self, handle, cls, structure):
        row = structure()
        if not self._info(handle, cls, ct.byref(row), ct.sizeof(row)):
            raise self._error("GetFileInformationByHandleEx")
        return row

    def final_path(self, handle):
        size = 1024
        for _ in range(5):
            buf = ct.create_unicode_buffer(size)
            length = self._final(handle, buf, size, 1)
            if not length:
                raise self._error("GetFinalPathNameByHandleW")
            if length < size:
                if len(buf.value.encode("utf-16-le")) // 2 != length:
                    raise ValueError("Unexpected handle path length.")
                return buf.value
            if length <= size or length > 32768:
                raise ValueError("Invalid handle path buffer length.")
            size = length
        raise ValueError("Handle path length changed repeatedly.")

    def metadata(self, handle, expected_volume, relative):
        if self._type(handle) != 1:
            raise ValueError("Only ordinary disk objects are supported.")
        tag = self._query(handle, 9, _Tag)
        if tag.attributes & _REPARSE or tag.tag:
            raise ValueError("Reparse points and mounted folders are unsupported.")
        volume, suffix = _guid_path_parts(self.final_path(handle))
        if volume != expected_volume or suffix != relative:
            raise ValueError("Handle resolved to a different volume or path.")
        ident = self._query(handle, 18, _Id)
        if not any(ident.identifier):
            raise ValueError("Filesystem did not provide a usable file identifier.")
        basic = self._query(handle, 0, _Basic)
        standard = self._query(handle, 1, _Standard)
        if (basic.attributes != tag.attributes or standard.delete_pending
                or bool(standard.directory) != bool(tag.attributes & _DIRECTORY)):
            raise ValueError("Conflicting or delete-pending handle metadata.")
        fid = f"{ident.serial:016x}:{bytes(ident.identifier).hex()}"
        if standard.directory:
            return PathMetadata(volume, fid, "directory", False)
        return PathMetadata(volume, fid, "file", False, standard.end,
                            f"{basic.creation}:{basic.write}:{basic.change}")


class _GuardedPathProvider:
    def __init__(self, api, path, volume):
        self.api, self.path, self.volume = api, path, volume
        self.components = tuple(_component_paths(path))
        self.handles, self.baseline = {}, {}
        self.closed = False

    def root_volume_id(self, root):
        if self.closed or root != self.path[:3]:
            raise ValueError("Root is outside this inspection.")
        return self.api.root_volume_id(root)

    def _read(self, path):
        return self.api.metadata(self.handles[path], self.volume, path[3:])

    def inspect_component(self, path):
        if self.closed or path not in self.components:
            raise PermissionError("Component is outside this exact inspection.")
        index = self.components.index(path)
        for ancestor in self.components[:index]:
            if ancestor not in self.handles:
                raise ValueError("Ancestor must be checked first.")
            if self._read(ancestor) != self.baseline[ancestor]:
                raise ValueError("Ancestor metadata changed during inspection.")
        if path not in self.handles:
            guid = "\\\\?\\Volume{" + self.volume + "}\\" + path[3:]
            self.handles[path] = self.api.open_component(guid)
            self.baseline[path] = self._read(path)
        current = self._read(path)
        if current != self.baseline[path]:
            raise ValueError("Component metadata changed during inspection.")
        return current

    def close(self):
        self.closed = True
        error = None
        for handle in reversed(tuple(self.handles.values())):
            try:
                self.api.close_component(handle)
            except OSError as exc:
                error = exc
        self.handles.clear()
        if error is not None:
            raise error


def inspect_windows_archive_path(
    view: DriveRegistryView, path: str, *, expected_location: ArchiveLocation,
    authorization: ExactPathAuthorization, native_metadata_authorized=False,
):
    """Opt-in single-file metadata only; not wired to normal startup."""
    if native_metadata_authorized is not True:
        raise PermissionError("Explicit native metadata authorization required.")
    path = _canonical_path(path)
    if type(authorization) is not ExactPathAuthorization or path not in authorization.paths:
        raise PermissionError("Path is outside the explicit authorized file scope.")
    if type(view) is not DriveRegistryView or type(expected_location) is not ArchiveLocation:
        raise ValueError("Exact current volume view and expected location are required.")
    if view.locate_path(path) != expected_location or path not in view.resolve_candidates(expected_location):
        raise ValueError("Candidate does not match current volume evidence.")
    api = _NativeHandleApi()
    provider = _GuardedPathProvider(api, path, expected_location.volume_id)
    previous = api.begin()
    try:
        return validate_archive_path(view, path, expected_location=expected_location,
                                     authorization=authorization, provider=provider)
    finally:
        try:
            provider.close()
        finally:
            api.end(previous)
