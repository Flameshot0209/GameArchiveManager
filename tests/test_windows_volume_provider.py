"""Volume detection tests exclusively use synthetic providers and fake Win32 calls."""
import ctypes
from ctypes import wintypes as wt

import pytest

from game_archive_manager.library import windows_volume_provider as provider
from game_archive_manager.library.drive_identity import (
    ArchiveLocation, KnownVolume, VolumeState, reconcile_volumes,
)

A = "01234567-89ab-4cde-8012-3456789abcde"
B = "11234567-89ab-4cde-8012-3456789abcde"
C = "21234567-89ab-4cde-8012-3456789abcde"
D, E, F = "D:\\", "E:\\", "F:\\"


def guid(vid):
    return "\\\\?\\Volume{" + vid + "}\\"


class MockApi:
    def __init__(self, rows):
        self.rows = rows
        self.enumeration_error = False
        self.root_override = {}
        self.label_error = set()
        self.mount_error = set()

    def volume_names(self):
        for name, *_ in self.rows:
            yield guid(name)
        if self.enumeration_error:
            raise OSError("enumeration interrupted")

    def mount_paths(self, name):
        if name in self.mount_error:
            raise OSError("mount read failed")
        return next(paths for vid, paths, _ in self.rows if guid(vid) == name)

    def root_volume_name(self, root):
        if root in self.root_override:
            return self.root_override[root]
        return next(guid(vid) for vid, paths, _ in self.rows if root in paths)

    def label(self, name):
        if name in self.label_error:
            raise OSError("label unavailable")
        return next(label for vid, _, label in self.rows if guid(vid) == name)


def test_detection_recognizes_letter_changes_and_ignores_labels_as_identity():
    initial = provider.collect_volume_snapshot(MockApi([(A, (D,), "Archive")]))
    before = reconcile_volumes((), initial.snapshot)
    location = before.locate_path(D + "Games\\Example.iso")
    next_result = provider.collect_volume_snapshot(MockApi([
        (B, (D,), "Archive"), (A, (F,), "Renamed"),
    ]))
    assert next_result.snapshot.complete and not next_result.issues
    after = reconcile_volumes(before.known_volumes, next_result.snapshot)
    assert after.resolve_candidates(location) == (F + "Games\\Example.iso",)
    assert after.locate_path(D + "Games\\Example.iso").volume_id == B


def test_multiple_roots_letterless_volumes_and_folder_mounts():
    result = provider.collect_volume_snapshot(MockApi([
        (A, (E, D), "Archive"), (B, ("C:\\Mounted\\Games\\",), ""), (C, (), "Hidden"),
    ]))
    assert result.snapshot.complete
    assert result.unsupported_mounts == ((B, "C:\\Mounted\\Games\\"),)
    view = reconcile_volumes((), result.snapshot)
    assert view.status_for(A).current_roots == (D, E)
    assert view.status_for(B).state is VolumeState.NO_DRIVE_LETTER
    assert view.status_for(C).state is VolumeState.NO_DRIVE_LETTER


@pytest.mark.parametrize("failure", ["enum", "mount", "label"])
def test_incomplete_metadata_cannot_mark_unseen_volume_offline(failure):
    api = MockApi([(A, (D,), "Archive"), (B, (E,), "Other")])
    if failure == "enum":
        api.enumeration_error = True
    elif failure == "mount":
        api.mount_error.add(guid(B))
    else:
        api.label_error.add(guid(B))
    result = provider.collect_volume_snapshot(api)
    assert not result.snapshot.complete and len(result.issues) == 1
    view = reconcile_volumes((KnownVolume(C, (F,), "Old"),), result.snapshot)
    assert view.status_for(C).state is VolumeState.UNKNOWN
    assert view.resolve_candidates(ArchiveLocation(A, "Example.iso")) == ()
    assert view.status_for(A).state is VolumeState.ONLINE


@pytest.mark.parametrize("rows,override", [
    ([(A, (D,), ""), (B, (D,), "")], {}),
    ([(A, (D, D), "")], {}),
    ([(A, (D,), ""), (A, (D,), "")], {}),
    ([(A, (D,), "")], {D: guid(B)}),
])
def test_conflicting_identity_discards_all_candidate_observations(rows, override):
    api = MockApi(rows)
    api.root_override = override
    result = provider.collect_volume_snapshot(api)
    assert not result.snapshot.complete and result.issues
    assert result.snapshot.observations == ()


@pytest.mark.parametrize("path", ["not a path", "D:relative", "D:\\..\\", "D:\\folder", "\x00"])
def test_malformed_mount_path_is_incomplete(path):
    result = provider.collect_volume_snapshot(MockApi([(A, (path,), "")]))
    assert not result.snapshot.complete and result.issues
    assert not result.snapshot.observations


def test_empty_complete_snapshot_distinct_from_failed_enumeration():
    api = MockApi([])
    known = (KnownVolume(A, (D,)),)
    assert reconcile_volumes(known, provider.collect_volume_snapshot(api).snapshot).status_for(A).state is VolumeState.OFFLINE
    api.enumeration_error = True
    assert reconcile_volumes(known, provider.collect_volume_snapshot(api).snapshot).status_for(A).state is VolumeState.UNKNOWN


def test_live_api_requires_explicit_opt_in(monkeypatch):
    calls = []
    monkeypatch.setattr(provider, "_Win32VolumeApi", lambda: calls.append(True) or MockApi([]))
    for value in (False, None, 1, "yes"):
        with pytest.raises(PermissionError):
            provider.detect_windows_volumes(authorized=value)
    assert calls == []
    assert provider.detect_windows_volumes(authorized=True).snapshot.complete
    assert calls == [True]


class FakeFunction:
    def __init__(self, call):
        self.call = call

    def __call__(self, *args):
        return self.call(*args)


class FakeKernel:
    """Fake all native functions; no actual Windows DLL is loaded."""
    def __init__(self):
        self.error = 0
        self.closed = []
        self.mode = 4
        self.modes = []
        self.first_fails = False
        self.next_error = 18
        self.close_fails = False
        self.info_fails = False
        self.mount_error = 0
        self.bad_required = None
        self.raw_mounts = D + "\x00" + E + "\x00\x00"
        self.mount_calls = []
        self.index = 0
        self.names = [guid(A), guid(B)]
        for name, method in (
            ("FindFirstVolumeW", self.first), ("FindNextVolumeW", self.next),
            ("FindVolumeClose", self.close), ("GetVolumePathNamesForVolumeNameW", self.mounts),
            ("GetVolumeNameForVolumeMountPointW", self.root_name),
            ("GetVolumeInformationW", self.info), ("GetThreadErrorMode", lambda: self.mode),
            ("SetThreadErrorMode", self.set_mode),
        ):
            setattr(self, name, FakeFunction(method))

    def first(self, buffer, size):
        if self.first_fails:
            self.error = 5
            return provider._INVALID_HANDLE
        buffer.value = self.names[0]
        self.index = 1
        return 123

    def next(self, handle, buffer, size):
        if self.index < len(self.names):
            buffer.value = self.names[self.index]
            self.index += 1
            return 1
        self.error = self.next_error
        return 0

    def close(self, handle):
        self.closed.append(handle)
        self.error = 6
        return not self.close_fails

    def mounts(self, name, buffer, size, required):
        self.mount_calls.append(size)
        required._obj.value = len(self.raw_mounts) if self.bad_required is None else self.bad_required
        if self.mount_error:
            self.error = self.mount_error
            return 0
        if len(self.raw_mounts) > size:
            self.error = 234
            return 0
        for i, char in enumerate(self.raw_mounts):
            buffer[i] = char
        return 1

    def root_name(self, root, buffer, size):
        buffer.value = guid(A)
        return 1

    def set_mode(self, mode, old):
        self.modes.append(mode)
        self.mode = mode
        return 1

    def info(self, name, buffer, size, *args):
        if self.info_fails:
            self.error = 21
            return 0
        buffer.value = "Synthetic Label"
        return 1

    def api(self):
        return provider._Win32VolumeApi(self, lambda: self.error)


def test_native_adapter_enumeration_closes_handle():
    fake = FakeKernel()
    assert tuple(fake.api().volume_names()) == (guid(A), guid(B))
    assert fake.closed == [123]
    assert fake.FindFirstVolumeW.restype == wt.HANDLE


@pytest.mark.parametrize("failure", ["first", "next", "close"])
def test_native_adapter_enumeration_errors_and_cleanup(failure):
    fake = FakeKernel()
    if failure == "first":
        fake.first_fails = True
    elif failure == "next":
        fake.next_error = 5
    else:
        fake.close_fails = True
    with pytest.raises(OSError):
        tuple(fake.api().volume_names())
    assert fake.closed == ([] if failure == "first" else [123])


def test_native_mount_buffer_growth_and_unicode():
    fake = FakeKernel()
    path = "C:\\" + "日本語" * 90 + "\\"
    fake.raw_mounts = D + "\x00" + path + "\x00\x00"
    assert fake.api().mount_paths(guid(A)) == (D, path)
    assert fake.mount_calls == [256, len(fake.raw_mounts)]


@pytest.mark.parametrize("raw", ["\x00", "\x00\x00", D + "\x00\x00"])
def test_native_mount_empty_and_single(raw):
    fake = FakeKernel()
    fake.raw_mounts = raw
    assert fake.api().mount_paths(guid(A)) == (() if raw.startswith("\x00") else (D,))


@pytest.mark.parametrize("required", [0, 255, 1_048_577])
def test_native_more_data_rejects_invalid_growth(required):
    fake = FakeKernel()
    fake.mount_error = 234
    fake.bad_required = required
    with pytest.raises(ValueError, match="buffer length"):
        fake.api().mount_paths(guid(A))


@pytest.mark.parametrize("raw", [D, D + "\x00", D + "\x00\x00" + E + "\x00\x00"])
def test_native_rejects_malformed_multisz(raw):
    fake = FakeKernel()
    fake.raw_mounts = raw
    with pytest.raises(ValueError):
        fake.api().mount_paths(guid(A))


def test_native_label_restores_error_mode_on_success_and_failure():
    fake = FakeKernel()
    api = fake.api()
    assert api.root_volume_name(D) == guid(A)
    assert api.label(guid(A)) == "Synthetic Label"
    assert fake.modes == [5, 4]
    fake.info_fails = True
    with pytest.raises(OSError, match="GetVolumeInformationW"):
        api.label(guid(A))
    assert fake.modes == [5, 4, 5, 4] and fake.mode == 4


def test_native_collection_end_to_end_with_fake_kernel_only():
    fake = FakeKernel()
    fake.names = [guid(A)]
    result = provider.collect_volume_snapshot(fake.api())
    assert result.snapshot.complete and not result.issues
    assert result.snapshot.observations[0].drive_roots == (D, E)
    assert result.snapshot.observations[0].label == "Synthetic Label"
    assert fake.closed == [123]
