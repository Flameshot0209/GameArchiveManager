"""No-overwrite Windows file transfer using held native source/destination leases.

Source is never deleted. Only the exact newly created staging handle is eligible
for rollback. A crash can leave a uniquely named pending copy; never guess its
ownership, and a complete matching destination can be reviewed and reused.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
import ctypes as ct
from ctypes import wintypes as wt
import re
import shutil

from .archive_path_evidence import ExactPathAuthorization, LocatedArchiveEvidence, _canonical_path
from .existing_archive import _ReadApi, selected_volume, verified_file
from .drive_identity import normalize_drive_root
from .pipeline_archive import _check_path, _safe_name
from .windows_path_metadata import (_GuardedPathProvider, _INVALID, _FLAGS, _Standard,
                                    inspect_windows_archive_path)
from .windows_volume_provider import _Win32VolumeApi


@dataclass(frozen=True)
class FolderEvidence:
    path: str
    volume_id: str
    file_id: str


def exact_file(path, *, expected_volume=None):
    path = _canonical_path(str(_check_path(path, file=True)))
    view = selected_volume(path, expected=expected_volume)
    return inspect_windows_archive_path(view, path, expected_location=view.locate_path(path),
                                        authorization=ExactPathAuthorization((path,)),
                                        native_metadata_authorized=True)


@contextmanager
def _folder_guard(path, expected=None, *, allow_root=False):
    raw = str(_check_path(path))
    root = len(raw)==3 and raw[1:]==':\\'
    if root and allow_root is not True:
        raise ValueError('Explicit drive-root selection is required')
    path = normalize_drive_root(raw) if root else _canonical_path(raw)
    if not Path(path).is_dir():
        raise ValueError("Select an existing ordinary folder, not an entire drive")
    view = selected_volume(path, expected=expected.volume_id if expected else None)
    volume = view.snapshot.observations[0].volume_id if root else view.locate_path(path).volume_id
    api = _CopyApi()
    mode = api.begin()
    guard = _GuardedPathProvider(api, path, volume)
    try:
        for component in guard.components:
            row = guard.inspect_component(component)
            if row.kind != "directory":
                raise ValueError("Destination traverses a non-directory")
        evidence = FolderEvidence(path, volume, row.file_id)
        if expected is not None and evidence != expected:
            raise ValueError("Selected destination folder changed; review again")
        def recheck():
            if (api.root_volume_id(path[:3]) != volume
                    or guard.inspect_component(path) != row):
                raise ValueError("Destination folder or volume changed")
        recheck()
        yield evidence, api, guard, recheck
    finally:
        try:
            guard.close()
        finally:
            api.end(mode)


def inspect_folder(path, *, allow_root=False):
    with _folder_guard(path, allow_root=allow_root) as (evidence, _, _, recheck):
        free = shutil.disk_usage(evidence.path).free
        recheck()
        return evidence, free


class _Rename(ct.Structure):
    _fields_ = [("flags", wt.DWORD), ("root", wt.HANDLE),
                ("length", wt.DWORD), ("name", wt.WCHAR * 1)]


class _CopyApi(_ReadApi):
    def __init__(self):
        super().__init__()
        k = ct.WinDLL("kernel32", use_last_error=True)
        bind = _Win32VolumeApi._bind
        self._write = bind(k, "WriteFile", wt.BOOL, wt.HANDLE, ct.c_void_p,
                           wt.DWORD, ct.POINTER(wt.DWORD), ct.c_void_p)
        self._flush = bind(k, "FlushFileBuffers", wt.BOOL, wt.HANDLE)
        self._seek = bind(k, "SetFilePointerEx", wt.BOOL, wt.HANDLE, ct.c_int64,
                          ct.POINTER(ct.c_int64), wt.DWORD)
        self._set = bind(k, "SetFileInformationByHandle", wt.BOOL, wt.HANDLE,
                         ct.c_int, ct.c_void_p, wt.DWORD)

    def create(self, path):
        handle = self._open(path, 0xC0010080, 0, None, 1, _FLAGS, None)
        if handle in (None, 0, _INVALID):
            raise self._error("Create exclusive staged copy")
        return handle

    def write(self, handle, chunk):
        count = wt.DWORD()
        buf = ct.create_string_buffer(chunk)
        if not self._write(handle, buf, len(chunk), ct.byref(count), None) or count.value != len(chunk):
            raise self._error("Write staged copy")

    def rewind(self, handle):
        if not self._flush(handle) or not self._seek(handle, 0, None, 0):
            raise self._error("Flush and rewind staged copy")

    def ordinary_single(self, handle, volume, relative):
        row = self.metadata(handle, volume, relative)
        if row.kind != "file" or self._query(handle, 1, _Standard).links != 1:
            raise ValueError("Staged copy is not one exclusively linked regular file")
        return row

    def publish(self, handle, name):
        encoded = name.encode("utf-16-le")
        size = max(ct.sizeof(_Rename), _Rename.name.offset + len(encoded) + 2)
        buffer = ct.create_string_buffer(size)
        header = _Rename.from_buffer(buffer)
        header.flags = 0  # never replace
        header.root = None
        header.length = len(encoded)
        ct.memmove(ct.addressof(buffer) + _Rename.name.offset, encoded, len(encoded))
        if not self._set(handle, 3, buffer, size):
            raise self._error("Publish staged file without replacement")

    def discard(self, handle):
        flag = ct.c_ubyte(1)
        if not self._set(handle, 4, ct.byref(flag), ct.sizeof(flag)):
            raise self._error("Discard exact newly created staged copy")


def _guid(volume, path):
    return '\\\\?\\Volume{' + volume + '}\\' + path[3:]


@contextmanager
def copied_file(source, folder, name, expected_sha256, *, confirmed=False,
                reuse_matching=False, cancelled=None, progress=None, allow_empty=False, allow_root=False):
    """Yield held, verified final evidence and a recheck callback.

    A matching existing final is reused only if independently expected bytes
    match *both* source and destination and the caller explicitly enabled retry.
    """
    if confirmed is not True:
        raise PermissionError("Explicit copy approval required")
    if (type(source) is not LocatedArchiveEvidence or type(folder) is not FolderEvidence
            or not _safe_name(name) or not re.fullmatch("[0-9a-f]{64}", expected_sha256)):
        raise ValueError("Exact reviewed source, destination and digest required")
    final = _canonical_path(str(Path(folder.path) / name))
    if final.casefold() == source.observed_path.casefold():
        raise ValueError("Source and destination are the same file")
    with _folder_guard(folder.path, folder, allow_root=allow_root) as (_, api, guard, folder_check):
        if Path(final).exists() or Path(final).is_symlink():
            if reuse_matching is not True:
                raise FileExistsError("Destination already exists; no overwrite")
            target = exact_file(final, expected_volume=folder.volume_id)
            if target.size_bytes != source.size_bytes:
                raise ValueError("Existing destination size differs")
            with verified_file(source, cancelled=cancelled, progress=progress, allow_empty=allow_empty) as (digest, source_check):
                with verified_file(target, cancelled=cancelled, allow_empty=allow_empty) as (other, target_check):
                    if digest != expected_sha256 or other != digest:
                        raise ValueError("Existing destination or source digest differs")
                    def recheck():
                        folder_check(); source_check(); target_check()
                    recheck()
                    yield target, recheck
            return
        if shutil.disk_usage(folder.path).free < source.size_bytes:
            raise ValueError("Insufficient destination free space")
        staged = _canonical_path(str(Path(folder.path) / (".gam-copy-" + uuid4().hex + ".pending")))
        handle = None
        published = False
        try:
            folder_check()
            handle = api.create(_guid(folder.volume_id, staged))
            created = api.ordinary_single(handle, folder.volume_id, staged[3:])
            if created.size_bytes != 0:
                raise ValueError("New staging file is not empty")
            with verified_file(source, cancelled=cancelled, progress=progress,
                               consume=lambda chunk: api.write(handle, chunk), allow_empty=allow_empty) as (digest, source_check):
                if digest != expected_sha256:
                    raise ValueError("Source digest differs from reviewed verification")
                api.rewind(handle)
                target_digest = sha256()
                count = 0
                for chunk in api.chunks(handle):
                    if cancelled and cancelled():
                        raise ValueError("Copy cancelled; source preserved")
                    count += len(chunk)
                    if count > source.size_bytes:
                        raise ValueError("Destination size changed")
                    target_digest.update(chunk)
                current = api.ordinary_single(handle, folder.volume_id, staged[3:])
                if (current.file_id != created.file_id or current.size_bytes != source.size_bytes
                        or count != source.size_bytes or target_digest.hexdigest() != digest):
                    raise ValueError("Destination verification failed")
                source_check(); folder_check()
                api.publish(handle, _guid(folder.volume_id, final))
                published = True
                final_row = api.ordinary_single(handle, folder.volume_id, final[3:])
                if final_row.file_id != created.file_id or final_row.size_bytes != count:
                    raise ValueError("Published file identity changed")
                location = selected_volume(final, expected=folder.volume_id).locate_path(final)
                result = LocatedArchiveEvidence(location, final, final_row.file_id,
                                                final_row.size_bytes, final_row.modified_token)
                def recheck():
                    source_check(); folder_check()
                    if api.ordinary_single(handle, folder.volume_id, final[3:]) != final_row:
                        raise ValueError("Published copy changed")
                recheck()
                yield result, recheck
        finally:
            if handle is not None:
                try:
                    if not published:
                        api.discard(handle)
                finally:
                    api.close_component(handle)
