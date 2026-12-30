"""Native Windows boundary tests on explicitly created temporary fixtures only."""
import os
import sys

import pytest

from game_archive_manager.library import windows_path_metadata as native
from game_archive_manager.library.archive_path_evidence import ExactPathAuthorization
from game_archive_manager.library.drive_identity import (
    ArchiveLocation, VolumeObservation, VolumeSnapshot, reconcile_volumes,
)

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Native Win32 fixture only")


@pytest.fixture
def fixture_volume(tmp_path):
    base = tmp_path.resolve()
    root = str(base)[:3].upper()
    api = native._NativeHandleApi()
    previous = api.begin()
    try:
        volume = api.root_volume_id(root)
    finally:
        api.end(previous)
    view = reconcile_volumes((), VolumeSnapshot((VolumeObservation(volume, (root,)),), True))
    return base, volume, view


def inspect(path, volume, view):
    text = str(path)
    return native.inspect_windows_archive_path(
        view, text, expected_location=ArchiveLocation(volume, text[3:]),
        authorization=ExactPathAuthorization((text,)), native_metadata_authorized=True,
    )


def test_native_directory_junction_refused_before_opening_child(fixture_volume, monkeypatch):
    import _winapi

    base, volume, view = fixture_volume
    target = base / "SyntheticTarget"
    target.mkdir()
    payload = b"synthetic archive fixture"
    original = target / "Example.iso"
    original.write_bytes(payload)
    junction = base / "SyntheticJunction"
    _winapi.CreateJunction(str(target), str(junction))
    try:
        assert junction.is_junction()
        calls = []
        original_open = native._NativeHandleApi.open_component

        def recorded_open(self, path):
            calls.append(path)
            return original_open(self, path)

        monkeypatch.setattr(native._NativeHandleApi, "open_component", recorded_open)
        with pytest.raises(ValueError, match="Reparse points"):
            inspect(junction / "Example.iso", volume, view)
        assert calls[-1].endswith("\\SyntheticJunction")
        assert not any(path.endswith("\\Example.iso") for path in calls)
        assert original.read_bytes() == payload
    finally:
        # Only remove the newly created junction, never recurse into its target.
        if junction.is_junction():
            os.rmdir(junction)
    assert original.read_bytes() == payload


def test_native_hardlinks_share_identity_not_separate_storage(fixture_volume):
    base, volume, view = fixture_volume
    payload = b"same contents do not prove physical identity"
    first = base / "Original.iso"
    linked = base / "Linked.iso"
    separate = base / "Separate.iso"
    first.write_bytes(payload)
    os.link(first, linked)
    separate.write_bytes(payload)
    a = inspect(first, volume, view)
    b = inspect(linked, volume, view)
    c = inspect(separate, volume, view)
    assert a.location != b.location
    assert a.physical_identity_candidate == b.physical_identity_candidate
    assert a.physical_identity_candidate != c.physical_identity_candidate
    assert a.size_bytes == b.size_bytes == c.size_bytes == len(payload)
    assert first.read_bytes() == linked.read_bytes() == separate.read_bytes() == payload


def test_native_missing_file_releases_parent_handles(fixture_volume):
    base, volume, view = fixture_volume
    folder = base / "SyntheticParent"
    folder.mkdir()
    with pytest.raises(OSError, match="CreateFileW"):
        inspect(folder / "Missing.iso", volume, view)
    renamed = base / "RenamedParent"
    folder.rename(renamed)
    assert renamed.is_dir()
    assert not (renamed / "Missing.iso").exists()


def test_native_directory_is_not_located_archive_file(fixture_volume):
    base, volume, view = fixture_volume
    folder = base / "Directory.iso"
    folder.mkdir()
    with pytest.raises(ValueError, match="ordinary"):
        inspect(folder, volume, view)
    assert folder.is_dir()
    assert list(folder.iterdir()) == []
