"""Synthetic hardware/profile and exact selected-volume native boundaries."""
import ctypes as ct
from dataclasses import replace
import json
import sys

import pytest

from game_archive_manager.core import setup_assessment as setup

ROOT = "E:\\"
GUID = "01234567-89ab-4cde-8012-3456789abcde"
OTHER = "11234567-89ab-4cde-8012-3456789abcde"
HOST = setup.HostEvidence("Windows", "AMD64", 26000, "Synthetic CPU", 16, 12,
                          32 * setup.GIB, 20 * setup.GIB)
DISK = setup.StorageEvidence(ROOT, "fixed", "NTFS", 2**40, 2**41, 2**40 + 1, False, True)


def test_trial_recommendations_separate_installation_and_profile():
    fixed = setup.recommend(setup.Assessment(HOST, DISK))
    assert (fixed.mode, fixed.profile) == ("standard", "balanced")
    flash = setup.recommend(setup.Assessment(HOST, replace(DISK, kind="removable")))
    assert (flash.mode, flash.profile) == ("portable", "conservative")
    slow = setup.recommend(setup.Assessment(replace(HOST, usable_cpus=2), DISK))
    assert (slow.mode, slow.profile) == ("standard", "conservative")
    assert "external USB" in " ".join(fixed.storage_warnings)


@pytest.mark.parametrize("host", [
    replace(HOST, total_memory=4*setup.GIB, available_memory=2*setup.GIB),
    replace(HOST, available_memory=0), replace(HOST, usable_cpus=None),
    replace(HOST, total_memory=None, available_memory=None),
    replace(HOST, windows_build=None), replace(HOST, architecture=None),
    replace(HOST, system="Linux"),
])
def test_low_or_unknown_host_is_conservative(host):
    assert setup.recommend(setup.Assessment(host, DISK)).profile == "conservative"


@pytest.mark.parametrize("disk", [
    setup.StorageEvidence(ROOT, "unknown"), setup.StorageEvidence(ROOT, "remote"),
    setup.StorageEvidence(ROOT, "unavailable"), replace(DISK, read_only=True),
    replace(DISK, caller_available=0),
])
def test_unusable_target_has_no_mode_recommendation(disk):
    r = setup.recommend(setup.Assessment(HOST, disk))
    assert (r.mode, r.profile) == (None, "conservative")


def test_fat_warning_and_no_unmeasured_performance_recommendation():
    r = setup.recommend(setup.Assessment(HOST, replace(DISK, filesystem="FAT32")))
    assert r.profile == "conservative"
    assert any("per-file" in x for x in r.storage_warnings)
    high = replace(HOST, logical_cpus=32, usable_cpus=32, total_memory=128*setup.GIB,
                   available_memory=110*setup.GIB)
    assert setup.recommend(setup.Assessment(high, DISK)).profile == "balanced"


@pytest.mark.parametrize("changes", [
    {"available_memory": HOST.total_memory+1}, {"usable_cpus": 99}, {"total_memory": True},
    {"logical_cpus": 0}, {"cpu_model": "invalid\nmodel"},
])
def test_invalid_host_fails_closed(changes):
    with pytest.raises(ValueError):
        replace(HOST, **changes)


@pytest.mark.parametrize("changes", [
    {"caller_available": 2**42}, {"identity_rechecked": False},
    {"kind": "remote"}, {"read_only": 0}, {"filesystem": None},
])
def test_invalid_volume_fails_closed(changes):
    with pytest.raises(ValueError):
        replace(DISK, **changes)


def test_portable_preview_relativizes_all_owned_locations():
    a = setup.preview_layout(ROOT, "GAM", "portable")
    b = setup.preview_layout("F:\\", "GAM", "portable")
    assert len(a.locations) == 9
    assert all(path.startswith(ROOT+"GAM") for _,path in a.locations)
    assert [(k, x[3:]) for k,x in a.locations] == [(k,x[3:]) for k,x in b.locations]
    assert dict(a.locations)["Extraction staging"] == ROOT+"GAM\\work\\extraction"
    assert len(setup.preview_layout(ROOT, "GAM", "standard").locations) == 1


@pytest.mark.parametrize("folder", ["", ".", "..", "..\\GAM", "GAM\\..", "C:\\x", "\\x", "NUL",
                                     "GAM\\CON.txt", "GAM.", "GAM ", "GAM/other", "a"*201])
def test_invalid_folder_never_produces_proposal(folder):
    with pytest.raises(ValueError):
        setup.preview_layout(ROOT, folder, "portable")


@pytest.mark.parametrize("root", ["E:", "E:\\GAM", "\\\\server\\share", "E:/", ""])
def test_invalid_drive_never_probed(root):
    with pytest.raises(ValueError):
        setup.collect(root, native_metadata_authorized=True)


def test_collect_requires_explicit_authorization():
    with pytest.raises(PermissionError):
        setup.collect(ROOT)


def test_canonical_round_trip_and_stale_child_output():
    raw = setup.encode(setup.Assessment(HOST, DISK)).encode()
    assert setup.decode(raw, expected_root=ROOT) == setup.Assessment(HOST, DISK)
    with pytest.raises(ValueError, match="different"):
        setup.decode(raw, expected_root="F:\\")
    for bad in (b"", b"{}"*9000, b"{}", b'{"host":{},"host":{},"storage":{}}',
                b'{"host":[],"storage":[]}', b'{"host":{},"storage":{}}'):
        with pytest.raises(ValueError):
            setup.decode(bad, expected_root=ROOT)
    value = json.loads(raw); del value["storage"]["issue"]
    with pytest.raises(ValueError):
        setup.decode(json.dumps(value).encode(), expected_root=ROOT)


class Fn:
    def __init__(self, f):
        self.f = f

    def __call__(self, *args):
        return self.f(*args)


def guid(value):
    return "\\\\?\\Volume{" + value + "}\\"


class Kernel:
    def __init__(self):
        self.mode = 4
        self.ids = [GUID, GUID]
        self.kinds = [3, 3]
        self.calls = []
        self.flags = 0
        self.ok = True
        self.GetVolumeNameForVolumeMountPointW = Fn(self.root)
        self.GetDiskFreeSpaceExW = Fn(self.capacity)
        self.GetThreadErrorMode = Fn(lambda: self.mode)
        self.SetThreadErrorMode = Fn(self.set_mode)
        self.GetDriveTypeW = Fn(self.kind)
        self.GetVolumeInformationW = Fn(self.info)
        self.GlobalMemoryStatusEx = Fn(self.memory)

    def set_mode(self, value, _):
        self.calls.append(("mode", value))
        self.mode = value
        return 1

    def root(self, path, buffer, size):
        assert path == ROOT
        self.calls.append(("root", path))
        buffer.value = guid(self.ids.pop(0))
        return 1

    def kind(self, root):
        assert root == ROOT
        self.calls.append(("kind", root))
        return self.kinds.pop(0)

    def info(self, path, name, n, serial, maximum, flags, fs, size):
        assert path == guid(GUID) and name is None and n == 0 and serial is None and maximum is None
        self.calls.append(("info", path))
        if not self.ok:
            return 0
        fs.value = "NTFS"
        ct.cast(flags, ct.POINTER(setup.wt.DWORD))[0] = self.flags
        return 1

    def capacity(self, path, avail, total, free):
        assert path == guid(GUID)
        self.calls.append(("capacity", path))
        for ptr, value in ((avail, 2**40+1), (total, 2**41+2), (free, 2**40+3)):
            ct.cast(ptr, ct.POINTER(ct.c_uint64))[0] = value
        return 1

    def memory(self, ptr):
        st = ct.cast(ptr, ct.POINTER(setup._MemoryStatus)).contents
        assert st.length == 64
        st.total, st.available = 32*setup.GIB, 17*setup.GIB
        return 1


def api(k):
    return setup._SetupWinApi(k, lambda: 21)


def test_native_64_bit_storage_and_memory_selected_guid_only():
    k = Kernel()
    k.flags = 0x00080000
    a = api(k)
    assert a.physical_memory() == (32*setup.GIB, 17*setup.GIB)
    assert a.storage(ROOT) == setup.StorageEvidence(ROOT, "fixed", "NTFS", 2**40+1,
                                                     2**41+2, 2**40+3, True, True)
    assert k.calls == [("mode",5),("kind",ROOT),("root",ROOT),("info",guid(GUID)),
                       ("capacity",guid(GUID)),("root",ROOT),("kind",ROOT),("mode",4)]
    assert k.mode == 4


@pytest.mark.parametrize("kind", [0, 1, 4, 5, 6])
def test_unknown_remote_optical_never_queried_for_capacity(kind):
    k = Kernel(); k.kinds = [kind]
    s = api(k).storage(ROOT)
    assert not s.identity_rechecked and s.caller_capacity is None
    assert k.calls == [("mode",5),("kind",ROOT),("mode",4)]


@pytest.mark.parametrize("failure", ["changed_id", "changed_kind", "info_error"])
def test_native_change_or_error_restores_error_mode(failure):
    k = Kernel()
    if failure == "changed_id":
        k.ids[-1] = OTHER
    elif failure == "changed_kind":
        k.kinds[-1] = 2
    else:
        k.ok = False
    with pytest.raises((ValueError,OSError)):
        api(k).storage(ROOT)
    assert k.mode == 4
    assert k.calls[-1] == ("mode",4)


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows selected temporary-volume observation")
def test_native_host_and_current_temporary_drive(tmp_path):
    # Read metadata only from the volume hosting this test's temporary directory.
    root = tmp_path.anchor
    before = tuple(tmp_path.iterdir())
    a = setup.collect(root, native_metadata_authorized=True)
    assert a.host.system == "Windows"
    assert a.host.windows_build and a.host.architecture
    assert a.host.total_memory and a.host.available_memory is not None
    assert a.storage.root == root.upper()
    assert a.storage.identity_rechecked and a.storage.caller_available is not None
    assert tuple(tmp_path.iterdir()) == before
    assert "serial" not in setup.encode(a).lower() and GUID not in setup.encode(a)
