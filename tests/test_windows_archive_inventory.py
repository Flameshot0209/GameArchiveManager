"""Native directory enumeration tests; all files are disposable fixtures."""
import ctypes as ct
import os
import struct
import sys

import pytest

from game_archive_manager.library import windows_archive_inventory as native
from game_archive_manager.library.archive_inventory import InventoryScope
from game_archive_manager.library.drive_identity import VolumeObservation, VolumeSnapshot, reconcile_volumes

A = "01234567-89ab-4cde-8012-3456789abcde"


def record(name, following=False):
    encoded = name.encode("utf-16-le")
    length = 68 + len(encoded)
    size = (length + 7) // 8 * 8
    buf = bytearray(size)
    struct.pack_into("<I", buf, 0, size if following else 0)
    struct.pack_into("<I", buf, 60, len(encoded))
    buf[68:length] = encoded
    return bytes(buf)


def test_parser_multiple_aligned_unicode_records():
    data = record("Example.iso", True) + record("日本語😀.zip")
    assert list(native._directory_names(data)) == ["Example.iso", "日本語😀.zip"]


@pytest.mark.parametrize("data", [
    b"\0" * 67, b"\0" * 68,
    record("x")[:69],
    struct.pack("<I", 1) + record("x")[4:],
    struct.pack("<I", 4096) + record("x")[4:],
    record("a\0b"),
])
def test_parser_refuses_malformed_record(data):
    with pytest.raises(ValueError):
        list(native._directory_names(data))


def test_parser_rejects_odd_length_and_overlapping_record():
    row = bytearray(record("Example.iso", True) + record("Other.zip"))
    struct.pack_into("<I", row, 60, 3)
    with pytest.raises(ValueError):
        list(native._directory_names(row))
    struct.pack_into("<I", row, 60, 22)
    struct.pack_into("<I", row, 0, 72)
    with pytest.raises(ValueError):
        list(native._directory_names(row))


def test_batches_restart_resume_and_end():
    api = object.__new__(native._NativeInventoryApi)
    calls = []
    batches = iter([record(".", True) + record("..", True) + record("A.iso"),
                    record("B.zip"), None])

    def info(handle, cls, buffer, size):
        calls.append((handle, cls, size))
        data = next(batches)
        if data is None:
            return 0
        ct.memmove(buffer, data, len(data))
        return 1

    api._info = info
    api._error_code = lambda: 18
    assert list(api.listing_names(7)) == ["A.iso", "B.zip"]
    assert calls == [(7, 15, 65536), (7, 14, 65536), (7, 14, 65536)]


def test_enumeration_error_not_end():
    api = object.__new__(native._NativeInventoryApi)
    api._info = lambda *args: 0
    api._error_code = lambda: 5
    with pytest.raises(OSError, match="Windows error 5"):
        list(api.listing_names(7))


def test_repeated_navigation_records_refused():
    api = object.__new__(native._NativeInventoryApi)
    data = record(".", True) + record(".")
    def info(h, cls, buf, size):
        ct.memmove(buf, data, len(data))
        return 1
    api._info = info
    with pytest.raises(ValueError, match="Repeated"):
        list(api.listing_names(7))


def test_listing_access_is_read_only():
    api = object.__new__(native._NativeInventoryApi)
    calls = []
    api._open = lambda *args: calls.append(args) or 7
    assert api.open_listing("test") == 7
    assert calls == [("test", 0x81, 1, None, 3, 0x02200000, None)]


def test_scope_rejects_listing_ancestors_and_outside_paths():
    scope = InventoryScope("D:\\Archive", A, (".iso",))
    provider = native._WindowsInventoryProvider(None, scope)
    for path in ("D:\\", "D:\\Outside", "D:\\ArchiveOther"):
        with pytest.raises(PermissionError):
            list(provider.children(path))
    with pytest.raises(PermissionError):
        provider.inspect_component("D:\\Outside")
    with pytest.raises(PermissionError):
        provider.root_volume_id("E:\\")


def test_authorization_and_volume_checks_before_native_api(monkeypatch):
    scope = InventoryScope("D:\\Archive", A, (".iso",))
    current = reconcile_volumes((), VolumeSnapshot((VolumeObservation(A, ("D:\\",)),), True))
    incomplete = reconcile_volumes((), VolumeSnapshot((), False))
    def fail():
        raise AssertionError("Must not open native API")
    monkeypatch.setattr(native, "_NativeInventoryApi", fail)
    for gate in (False, 1, None):
        with pytest.raises(PermissionError):
            native.inventory_windows_archives(current, scope, native_inventory_authorized=gate)
    with pytest.raises(ValueError):
        native.inventory_windows_archives(incomplete, scope, native_inventory_authorized=True)


@pytest.fixture
def fixture_inventory(tmp_path):
    if sys.platform != "win32":
        pytest.skip("Native Windows fixture only")
    base = tmp_path.resolve()
    root = str(base)[:3].upper()
    api = native._NativeInventoryApi()
    mode = api.begin()
    try:
        volume = api.root_volume_id(root)
    finally:
        api.end(mode)
    current = reconcile_volumes((), VolumeSnapshot((VolumeObservation(volume, (root,)),), True))
    return base, volume, current


def scan(fixture, **limits):
    base, volume, current = fixture
    scope = InventoryScope(str(base), volume, (".iso", ".zip"), **limits)
    return native.inventory_windows_archives(current, scope, native_inventory_authorized=True)


def test_native_inventory_nested_files_and_hardlinks(fixture_inventory):
    base, _, _ = fixture_inventory
    sub = base / "PS2"
    sub.mkdir()
    first = sub / "Example.ISO"
    first.write_bytes(b"synthetic")
    link = base / "Linked.iso"
    os.link(first, link)
    (base / "Separate.zip").write_bytes(b"synthetic")
    (base / "Notes.txt").write_bytes(b"not an archive")
    result = scan(fixture_inventory)
    assert result.reviewable, result.issues
    assert result.entries_seen == 5
    rows = {e.observed_path: e for e in result.candidates}
    assert set(rows) == {str(first), str(link), str(base / "Separate.zip")}
    assert rows[str(first)].physical_identity_candidate == rows[str(link)].physical_identity_candidate
    assert rows[str(first)].physical_identity_candidate != rows[str(base / "Separate.zip")].physical_identity_candidate
    assert all(e.size_bytes == 9 for e in rows.values())
    assert first.read_bytes() == b"synthetic"
    sub.rename(base / "Renamed")  # no retained handle after completion


def test_native_empty_inventory_and_budget_cleanup(fixture_inventory):
    base, _, _ = fixture_inventory
    empty = scan(fixture_inventory)
    assert empty.reviewable and empty.entries_seen == 0
    for name in ("A.iso", "B.iso"):
        (base / name).write_bytes(b"x")
    partial = scan(fixture_inventory, max_entries=1)
    assert not partial.reviewable and partial.entries_seen == 1
    assert "entry limit" in partial.issues[0].reason
    (base / "A.iso").rename(base / "Renamed.iso")


def test_native_junction_never_lists_target(fixture_inventory, monkeypatch):
    import _winapi
    base, _, _ = fixture_inventory
    root = base / "Selected"
    root.mkdir()
    target = base / "Outside"
    target.mkdir()
    original = target / "Example.iso"
    original.write_bytes(b"outside scope fixture")
    junction = root / "Junction"
    _winapi.CreateJunction(str(target), str(junction))
    calls = []
    original_open = native._NativeInventoryApi.open_listing
    def recorded(self, path):
        calls.append(path)
        return original_open(self, path)
    monkeypatch.setattr(native._NativeInventoryApi, "open_listing", recorded)
    try:
        result = scan((root, fixture_inventory[1], fixture_inventory[2]))
        assert not result.reviewable and not result.candidates
        assert "Reparse points" in result.issues[0].reason
        assert len(calls) == 1 and calls[0].endswith("\\Selected")
        assert original.read_bytes() == b"outside scope fixture"
    finally:
        if junction.is_junction():
            os.rmdir(junction)
    assert original.exists()


def test_native_multiple_listing_buffers(fixture_inventory):
    base, volume, _ = fixture_inventory
    names = {f"Fixture-{i:03d}-" + "x" * 100 + ".iso" for i in range(300)}
    for name in names:
        (base / name).touch()
    api = native._NativeInventoryApi()
    mode = api.begin()
    try:
        handle = api.open_listing("\\\\?\\Volume{" + volume + "}\\" + str(base)[3:])
        try:
            assert set(api.listing_names(handle)) == names
        finally:
            api.close_component(handle)
    finally:
        api.end(mode)
