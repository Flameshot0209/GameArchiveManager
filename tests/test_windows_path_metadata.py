"""Fake Windows calls plus one native fixture test, never real archives."""
import ctypes as ct
from dataclasses import replace
import sys
import pytest
from game_archive_manager.library import windows_path_metadata as native
from game_archive_manager.library.archive_path_evidence import ExactPathAuthorization, PathMetadata
from game_archive_manager.library.drive_identity import (
    ArchiveLocation, VolumeObservation, VolumeSnapshot, reconcile_volumes,
)

A = "01234567-89ab-4cde-8012-3456789abcde"
B = "11234567-89ab-4cde-8012-3456789abcde"
D = "D:\\"
REL = "Games\\Example.iso"
PATH = D + REL
LOC = ArchiveLocation(A, REL)
GUID = "\\\\?\\Volume{" + A + "}\\"


class Function:
    def __init__(self, fn):
        self.fn = fn
    def __call__(self, *args):
        return self.fn(*args)


class Kernel:
    def __init__(self):
        self.opens, self.closes = [], []
        self.mode, self.attr, self.tag, self.deleted, self.kind = 4, 0, 0, 0, 1
        self.final = GUID + REL
        self.zero_id = False
        self.fail_info = None
        for name, fn in [
            ("CreateFileW", self.open), ("CloseHandle", self.close),
            ("GetFileType", lambda h: self.kind), ("GetFileInformationByHandleEx", self.info),
            ("GetFinalPathNameByHandleW", self.final_path),
            ("GetVolumeNameForVolumeMountPointW", self.root),
            ("GetThreadErrorMode", lambda: self.mode), ("SetThreadErrorMode", self.set_mode),
        ]:
            setattr(self, name, Function(fn))
    def open(self, *args):
        self.opens.append(args)
        return 123
    def close(self, h):
        self.closes.append(h)
        return 1
    def info(self, h, cls, pointer, size):
        if self.fail_info == cls:
            return 0
        row = pointer._obj
        assert ct.sizeof(row) == size
        if cls == 9:
            row.attributes, row.tag = self.attr, self.tag
        elif cls == 18:
            row.serial, row.identifier[0] = 7, 0 if self.zero_id else 42
        elif cls == 0:
            row.attributes, row.creation, row.write, row.change = self.attr, 10, 20, 30
        elif cls == 1:
            row.end, row.directory, row.delete_pending = 1234, bool(self.attr & 16), self.deleted
        else:
            raise AssertionError(cls)
        return 1
    def final_path(self, h, buf, size, flags):
        assert flags == 1
        if len(self.final) >= size:
            return len(self.final) + 1
        buf.value = self.final
        return len(self.final)
    def root(self, root, buf, size):
        buf.value = GUID
        return 1
    def set_mode(self, mode, old):
        self.mode = mode
        return 1
    def api(self):
        return native._NativeHandleApi(self, lambda: 5)


def test_native_read_only_contract():
    k = Kernel()
    api = k.api()
    assert [ct.sizeof(c) for c in (native._Id, native._Basic, native._Standard, native._Tag)] == [24, 40, 24, 8]
    h = api.open_component(GUID + REL)
    assert k.opens == [(GUID + REL, 0x80, 1, None, 3, 0x02200000, None)]
    meta = api.metadata(h, A, REL)
    assert meta.size_bytes == 1234 and meta.modified_token == "10:20:30"
    assert meta.file_id == "0000000000000007:2a" + "00" * 15
    assert api.root_volume_id(D) == A
    api.close_component(h)
    assert k.closes == [123]


@pytest.mark.parametrize("change", [
    {"attr": 0x400}, {"tag": 1}, {"deleted": 1}, {"kind": 2}, {"zero_id": True},
    {"final": GUID + "Other.iso"}, {"final": GUID.replace(A, B) + REL}, {"final": PATH},
])
def test_bad_handle_metadata(change):
    k = Kernel()
    for name, value in change.items():
        setattr(k, name, value)
    with pytest.raises(ValueError):
        k.api().metadata(123, A, REL)


@pytest.mark.parametrize("cls", [9, 18, 0, 1])
def test_native_query_error(cls):
    k = Kernel()
    k.fail_info = cls
    with pytest.raises(OSError, match="GetFileInformation"):
        k.api().metadata(123, A, REL)


def test_buffer_growth_and_mode_restore():
    k = Kernel()
    k.final = GUID + "x" * 1100
    api = k.api()
    assert api.final_path(123) == k.final
    previous = api.begin()
    assert previous == 4 and k.mode == 5
    api.end(previous)
    assert k.mode == 4


class Fake:
    def __init__(self):
        self.opens, self.closes, self.events = [], [], []
        self.roots = [A] * 4
        self.rows = {"": PathMetadata(A, "root", "directory", False),
                     "Games": PathMetadata(A, "folder", "directory", False),
                     REL: PathMetadata(A, "file", "file", False, 5, "stamp")}
        self.fail = None
        self.change = False
        self.counts = {}
    def begin(self):
        self.events.append("begin")
        return 4
    def end(self, previous):
        assert previous == 4
        self.events.append("end")
    def root_volume_id(self, root):
        return self.roots.pop(0)
    def open_component(self, path):
        assert path.startswith(GUID)
        suffix = path[len(GUID):]
        self.opens.append(suffix)
        return suffix
    def metadata(self, h, vol, rel):
        assert h == rel and vol == A
        self.counts[h] = self.counts.get(h, 0) + 1
        if h == self.fail:
            raise OSError("synthetic failure")
        row = self.rows[h]
        if self.change and h == "Games" and self.counts[h] > 2:
            return replace(row, file_id="changed")
        return row
    def close_component(self, h):
        self.closes.append(h)


def view(volume=A, root=D):
    return reconcile_volumes((), VolumeSnapshot((VolumeObservation(volume, (root,)),), True))


def inspect(api, monkeypatch, **kwargs):
    monkeypatch.setattr(native, "_NativeHandleApi", lambda: api)
    return native.inspect_windows_archive_path(view(), PATH, expected_location=LOC,
        authorization=ExactPathAuthorization((PATH,)), **kwargs)


def test_guarded_open_and_cleanup(monkeypatch):
    api = Fake()
    result = inspect(api, monkeypatch, native_metadata_authorized=True)
    assert result.size_bytes == 5 and result.file_id == "file"
    assert api.opens == ["", "Games", REL] and api.closes == [REL, "Games", ""]
    assert api.events == ["begin", "end"]


@pytest.mark.parametrize("failed", ["", "Games", REL])
def test_cleanup_on_failure(monkeypatch, failed):
    api = Fake()
    api.fail = failed
    with pytest.raises(OSError, match="synthetic"):
        inspect(api, monkeypatch, native_metadata_authorized=True)
    assert api.closes == list(reversed(api.opens))
    assert api.events == ["begin", "end"]


def test_ancestor_change_refuses_file_open(monkeypatch):
    api = Fake()
    api.change = True
    with pytest.raises(ValueError, match="Ancestor"):
        inspect(api, monkeypatch, native_metadata_authorized=True)
    assert REL not in api.opens and api.closes == list(reversed(api.opens))


def test_wrong_root_refuses_component_open(monkeypatch):
    api = Fake()
    api.roots[0] = B
    with pytest.raises(ValueError, match="Drive root"):
        inspect(api, monkeypatch, native_metadata_authorized=True)
    assert api.opens == [] and api.events == ["begin", "end"]


@pytest.mark.parametrize("gate", [False, 1, None])
def test_explicit_gate(monkeypatch, gate):
    api = Fake()
    with pytest.raises(PermissionError):
        inspect(api, monkeypatch, native_metadata_authorized=gate)
    assert api.events == []


def test_unauthorized_path_refused_before_api(monkeypatch):
    def fail():
        raise AssertionError("must not instantiate API")
    monkeypatch.setattr(native, "_NativeHandleApi", fail)
    with pytest.raises(PermissionError):
        native.inspect_windows_archive_path(view(), PATH, expected_location=LOC,
            authorization=ExactPathAuthorization((D + "Other.iso",)), native_metadata_authorized=True)


@pytest.mark.skipif(sys.platform != "win32", reason="Native Win32 fixture only")
def test_real_native_metadata_on_synthetic_fixture(tmp_path):
    fixture = tmp_path.resolve() / "NativeFixture.iso"
    payload = b"synthetic data, not a game archive"
    fixture.write_bytes(payload)
    path = str(fixture)
    root = path[:3].upper()
    api = native._NativeHandleApi()
    mode = api.begin()
    try:
        volume = api.root_volume_id(root)
        location = ArchiveLocation(volume, path[3:])
        h = api.open_component("\\\\?\\Volume{" + volume + "}\\" + path[3:])
        try:
            meta = api.metadata(h, volume, location.relative_path)
            assert meta.kind == "file" and meta.size_bytes == len(payload)
        finally:
            api.close_component(h)
    finally:
        api.end(mode)
    result = native.inspect_windows_archive_path(view(volume, root), path, expected_location=location,
        authorization=ExactPathAuthorization((path,)), native_metadata_authorized=True)
    assert result.size_bytes == len(payload) and result.file_id == meta.file_id
    assert fixture.read_bytes() == payload
