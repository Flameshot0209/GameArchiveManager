"""Synthetic Win32 boundaries and one explicitly scoped temporary-volume test."""
from contextlib import contextmanager
import ctypes as ct
import sys
import pytest

from game_archive_manager.library import windows_storage_capacity as native
from game_archive_manager.library.drive_identity import VolumeObservation, VolumeSnapshot, reconcile_volumes
from game_archive_manager.library.storage_reservation import CapacityReading, CapacityScope, StorageReservationLedger
from test_storage_reservation import A, B, D, E, F, SA, SB, demand, view


def guid(vid):
    return "\\\\?\\Volume{" + vid + "}\\"


class Fn:
    def __init__(self, method):
        self.method = method

    def __call__(self, *args):
        return self.method(*args)


class Kernel:
    def __init__(self):
        self.calls = []
        self.mode = 4
        self.fail = set()
        self.ids = {D: A, E: B}
        self.available = 2**40 + 17
        self.free = 2**41 + 19
        self.GetVolumeNameForVolumeMountPointW = Fn(self.root)
        self.GetDiskFreeSpaceExW = Fn(self.capacity)
        self.GetThreadErrorMode = Fn(lambda: self.mode)
        self.SetThreadErrorMode = Fn(self.set_mode)

    def root(self, path, buf, length):
        self.calls.append(("root", path))
        if "root" in self.fail:
            return 0
        buf.value = guid(self.ids[path])
        return 1

    def capacity(self, path, available, total, free):
        self.calls.append(("capacity", path))
        assert total is None
        if "capacity" in self.fail:
            return 0
        ct.cast(available, ct.POINTER(ct.c_uint64))[0] = self.available
        ct.cast(free, ct.POINTER(ct.c_uint64))[0] = self.free
        return 1

    def set_mode(self, mode, old):
        self.calls.append(("mode", mode))
        if (mode == 5 and "begin" in self.fail) or (mode == 4 and "restore" in self.fail):
            return 0
        self.mode = mode
        return 1


def adapter(kernel, current=None, scopes=(SA,)):
    return native._ScopedWindowsCapacityProvider(view() if current is None else current,
        scopes, lambda: native._NativeCapacityApi(kernel, lambda: 21))


def test_native_64_bit_values_guid_path_and_error_mode():
    k = Kernel()
    p = adapter(k)
    assert not k.calls
    assert p.root_volume_id(D) == A
    reading = p.capacity(D)
    assert reading == CapacityReading(k.available, k.free)
    assert reading.usable_bytes == k.available
    assert k.calls == [("mode", 5), ("root", D), ("mode", 4),
                       ("mode", 5), ("root", D), ("capacity", guid(A)), ("root", D), ("mode", 4)]
    assert k.mode == 4


def test_zero_capacity_is_valid_not_an_api_failure():
    k = Kernel()
    k.available = k.free = 0
    assert adapter(k).capacity(D) == CapacityReading(0, 0)


@pytest.mark.parametrize("root", [E, F, "d:\\", "D:\\Archive", None, "D:"])
def test_outside_exact_root_scope_not_probed(root):
    k = Kernel()
    p = adapter(k)
    for method in (p.root_volume_id, p.capacity):
        with pytest.raises(PermissionError):
            method(root)
    assert not k.calls


@pytest.mark.parametrize("current", [
    view(complete=False), view(VolumeObservation(B, (D,))),
    view(VolumeObservation(A, ())), view(VolumeObservation(A, (F,))),
])
def test_invalid_volume_view_prevents_even_direct_provider_calls(current):
    k = Kernel()
    p = adapter(k, current)
    with pytest.raises(ValueError):
        p.capacity(D)
    with pytest.raises(ValueError):
        p.root_volume_id(D)
    assert not k.calls


def test_changed_root_identity_before_capacity_refuses_guid_query():
    k = Kernel()
    k.ids[D] = B
    with pytest.raises(ValueError, match="before"):
        adapter(k).capacity(D)
    assert k.calls == [("mode", 5), ("root", D), ("mode", 4)]


def test_changed_root_identity_during_capacity_refuses_sample():
    k = Kernel()
    original = k.GetDiskFreeSpaceExW.method
    def changed(*args):
        result = original(*args)
        k.ids[D] = B
        return result
    k.GetDiskFreeSpaceExW.method = changed
    with pytest.raises(ValueError, match="during"):
        adapter(k).capacity(D)
    assert ("capacity", guid(A)) in k.calls and k.mode == 4


@pytest.mark.parametrize("failure,expected", [
    ("root", "GetVolumeNameForVolumeMountPointW"),
    ("capacity", "GetDiskFreeSpaceExW"),
    ("begin", "SetThreadErrorMode"),
    ("restore", "Restore thread error mode"),
])
def test_native_error_propagates_and_restores_mode_when_possible(failure, expected):
    k = Kernel()
    k.fail.add(failure)
    with pytest.raises(OSError, match=expected):
        adapter(k).capacity(D)
    if failure != "restore":
        assert k.mode == 4
    if failure == "begin":
        assert k.calls == [("mode", 5)]
    if failure == "root":
        assert ("capacity", guid(A)) not in k.calls


def test_malformed_native_root_path_refused():
    k = Kernel()
    def malformed(path, buf, length):
        buf.value = A
        return 1
    k.GetVolumeNameForVolumeMountPointW.method = malformed
    with pytest.raises(ValueError, match="invalid volume GUID"):
        adapter(k).capacity(D)
    assert k.mode == 4


def test_public_factory_authorization_and_explicit_scope(monkeypatch):
    calls = []
    monkeypatch.setattr(native, "_NativeCapacityApi", lambda: calls.append(True))
    for gate in (False, 1, None):
        with pytest.raises(PermissionError):
            native.windows_capacity_provider(view(), (SA,), native_capacity_authorized=gate)
        with pytest.raises(PermissionError):
            native.observe_windows_capacity(view(), (SA,), native_capacity_authorized=gate)
    for scopes in ((), [SA], (SA, SA), (SA, CapacityScope(A, F)), (SA, CapacityScope(B, D))):
        with pytest.raises(ValueError):
            native.windows_capacity_provider(view(), scopes, native_capacity_authorized=True)
    native.windows_capacity_provider(view(), (SA,), native_capacity_authorized=True)
    assert not calls


def test_observation_and_reservation_use_native_scoped_adapter(monkeypatch):
    k = Kernel()
    k.available, k.free = 70, 100
    monkeypatch.setattr(native, "_NativeCapacityApi", lambda: original(k, lambda: 21))
    original = NativeApi
    result = native.observe_windows_capacity(view(), (SA,), native_capacity_authorized=True)
    assert result[0].reading == CapacityReading(70, 100) and result[0].reason is None
    book = StorageReservationLedger(safety_floor_bytes=10, development_mode=True)
    p = native.windows_capacity_provider(view(), (SA,), native_capacity_authorized=True)
    decision = book.try_reserve(demand(), view=view(), scopes=(SA,), provider=p, capacity_authorized=True)
    assert decision.admitted and decision.volumes[0].available_for_job_bytes == 60
    k.fail.add("capacity")
    result = native.observe_windows_capacity(view(), (SA,), native_capacity_authorized=True)
    assert result[0].reading is None and "GetDiskFreeSpaceExW" in result[0].reason
    deferred = book.try_reserve(demand("two"), view=view(), scopes=(SA,), provider=p, capacity_authorized=True)
    assert deferred.status == "deferred_capacity_unknown" and len(book.active) == 1


NativeApi = native._NativeCapacityApi


def test_incomplete_view_observation_does_not_instantiate_api(monkeypatch):
    monkeypatch.setattr(native, "_NativeCapacityApi", lambda: pytest.fail("Unexpected native API"))
    result = native.observe_windows_capacity(view(complete=False), (SA,), native_capacity_authorized=True)
    assert result[0].reason == "incomplete_volume_snapshot"


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows temporary-volume metadata only")
def test_native_capacity_on_disposable_fixture_host_volume(tmp_path):
    # Explicitly identify only the volume hosting this test's disposable folder.
    # This is a real volume-level metadata query, not a synthetic volume or an
    # archive-directory scan. No capacity values are printed or written to files.
    folder = tmp_path.resolve(strict=True)
    root = str(folder)[:3].upper()
    api = NativeApi()
    with api.quiet_errors():
        vid = api.root_volume_id(root)
    current = reconcile_volumes((), VolumeSnapshot((VolumeObservation(vid, (root,)),), True))
    scope = CapacityScope(vid, root)
    sample, = native.observe_windows_capacity(current, (scope,), native_capacity_authorized=True)
    assert sample.reason is None and type(sample.reading) is CapacityReading
    assert sample.reading.usable_bytes == min(sample.reading.caller_available_bytes, sample.reading.volume_free_bytes)
    assert not tuple(folder.iterdir())
