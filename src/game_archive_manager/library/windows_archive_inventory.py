"""Explicit Windows directory inventory, using a checked directory handle.

No startup integration, archive content reads, hashes or database writes.
Enumeration is bounded by the inventory engine. Ancestor handles are retained
during each native operation. Absolute opens and repeated checks are not an
atomic security sandbox; results are transient observations.
"""
from __future__ import annotations

from contextlib import contextmanager
import ctypes as ct
import struct

from .archive_inventory import InventoryScope, inventory_archives
from .archive_path_evidence import _canonical_path, _component_paths
from .drive_identity import ArchiveLocation, DriveRegistryView
from .windows_path_metadata import (
    _NativeHandleApi, _GuardedPathProvider, _Basic, _INVALID, _READ_ATTRIBUTES,
    _SHARE_READ, _OPEN_EXISTING, _FLAGS,
)

_LIST_DIRECTORY = 1
_FILE_FULL_DIRECTORY_INFO = 14
_FILE_FULL_DIRECTORY_RESTART_INFO = 15
_ERROR_NO_MORE_FILES = 18
_BUFFER_SIZE = 65536
_NAME_OFFSET = 68  # FILE_FULL_DIR_INFO.FileName byte offset


def _directory_names(data):
    """Parse aligned FILE_FULL_DIR_INFO records, never read outside the buffer."""
    offset = 0
    while True:
        if len(data) - offset < _NAME_OFFSET:
            raise ValueError("Truncated directory record.")
        next_offset = struct.unpack_from("<I", data, offset)[0]
        name_bytes = struct.unpack_from("<I", data, offset + 60)[0]
        end = offset + _NAME_OFFSET + name_bytes
        if not name_bytes or name_bytes % 2 or end > len(data):
            raise ValueError("Invalid directory name length.")
        if next_offset and (next_offset % 8 or next_offset < _NAME_OFFSET + name_bytes
                            or offset + next_offset + _NAME_OFFSET > len(data)):
            raise ValueError("Invalid directory record offset.")
        name = data[offset + _NAME_OFFSET:end].decode("utf-16-le")
        if "\x00" in name:
            raise ValueError("Directory name contains a null character.")
        yield name
        if not next_offset:
            return
        offset += next_offset


class _NativeInventoryApi(_NativeHandleApi):
    def open_listing(self, path):
        handle = self._open(path, _READ_ATTRIBUTES | _LIST_DIRECTORY, _SHARE_READ,
                            None, _OPEN_EXISTING, _FLAGS, None)
        if handle in (None, 0, _INVALID):
            raise self._error("CreateFileW directory listing")
        return handle

    def directory_stamp(self, handle):
        row = self._query(handle, 0, _Basic)
        return row.creation, row.write, row.change

    def listing_names(self, handle):
        cls = _FILE_FULL_DIRECTORY_RESTART_INFO
        dots = set()
        while True:
            buffer = ct.create_string_buffer(_BUFFER_SIZE)
            if not self._info(handle, cls, buffer, len(buffer)):
                code = self._error_code()
                if code == _ERROR_NO_MORE_FILES:
                    return
                raise OSError(code, f"Directory enumeration failed (Windows error {code})")
            cls = _FILE_FULL_DIRECTORY_INFO
            for name in _directory_names(buffer.raw):
                if name in (".", ".."):
                    if name in dots:
                        raise ValueError("Repeated directory navigation entry.")
                    dots.add(name)
                else:
                    yield name


class _WindowsInventoryProvider:
    """Private scope-bound provider; only listing uses directory-list access."""

    def __init__(self, api, scope):
        self.api = api
        self.scope = scope
        self.ancestors = frozenset(_component_paths(scope.directory))

    def root_volume_id(self, root):
        if root != self.scope.directory[:3]:
            raise PermissionError("Root outside inventory scope.")
        return self.api.root_volume_id(root)

    def _guid(self, path):
        return "\\\\?\\Volume{" + self.scope.volume_id + "}\\" + path[3:]

    def _path(self, path):
        if path == self.scope.directory[:3]:
            return path
        if _canonical_path(path) != path:
            raise ValueError("Noncanonical inventory path.")
        if path not in self.ancestors and not path.startswith(self.scope.directory + "\\"):
            raise PermissionError("Path outside inventory scope.")
        return path

    @contextmanager
    def _guard(self, path):
        path = self._path(path)
        if path == self.scope.directory[:3]:
            handle = self.api.open_component(self._guid(path))
            try:
                meta = self.api.metadata(handle, self.scope.volume_id, "")
                if meta.kind != "directory":
                    raise ValueError("Volume root is not a directory.")
                yield meta, None
            finally:
                self.api.close_component(handle)
            return
        guard = _GuardedPathProvider(self.api, path, self.scope.volume_id)
        try:
            for component in guard.components:
                meta = guard.inspect_component(component)
                if component != path and meta.kind != "directory":
                    raise ValueError("Inventory ancestor is not an ordinary directory.")
            yield meta, guard
        finally:
            guard.close()

    def inspect_component(self, path):
        with self._guard(path) as (meta, _):
            return meta

    def children(self, directory):
        self._path(directory)
        if (directory != self.scope.directory
                and not directory.startswith(self.scope.directory + "\\")):
            raise PermissionError("Cannot list an inventory ancestor.")
        with self._guard(directory) as (expected, guard):
            if expected.kind != "directory":
                raise ValueError("Inventory listing requires an ordinary directory.")
            # The listing handle is checked against the retained metadata handle.
            handle = self.api.open_listing(self._guid(directory))
            iterator = None
            try:
                def check():
                    if (guard.inspect_component(directory) != expected
                            or self.api.metadata(handle, self.scope.volume_id, directory[3:]) != expected):
                        raise ValueError("Directory listing identity changed.")

                check()
                stamp = self.api.directory_stamp(handle)
                iterator = iter(self.api.listing_names(handle))
                for name in iterator:
                    check()
                    if self.api.directory_stamp(handle) != stamp:
                        raise ValueError("Directory changed during enumeration.")
                    yield name
                check()
                if self.api.directory_stamp(handle) != stamp:
                    raise ValueError("Directory changed during enumeration.")
            finally:
                try:
                    if iterator is not None and hasattr(iterator, "close"):
                        iterator.close()
                finally:
                    self.api.close_component(handle)


def inventory_windows_archives(view: DriveRegistryView, scope: InventoryScope, *,
                               native_inventory_authorized=False, cancelled=None):
    """Explicit opt-in inventory of one selected directory, no content reads."""
    if native_inventory_authorized is not True:
        raise PermissionError("Explicit native inventory authorization required.")
    if type(view) is not DriveRegistryView or type(scope) is not InventoryScope:
        raise ValueError("Exact volume view and inventory scope required.")
    location = ArchiveLocation(scope.volume_id, scope.directory[3:])
    if (view.locate_path(scope.directory) != location
            or scope.directory not in view.resolve_candidates(location)):
        raise ValueError("Inventory directory does not match current volume evidence.")
    api = _NativeInventoryApi()
    previous = api.begin()
    try:
        return inventory_archives(view, scope, provider=_WindowsInventoryProvider(api, scope),
                                  authorized=True, cancelled=cancelled)
    finally:
        api.end(previous)
