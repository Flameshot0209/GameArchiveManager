"""Synthetic drive observations only; no real storage devices or archive paths."""
import pytest

from game_archive_manager.library.drive_identity import (
    ArchiveLocation, KnownVolume, VolumeObservation, VolumeSnapshot, VolumeState,
    normalize_volume_id, normalize_drive_root, normalize_relative_path, reconcile_volumes,
)

A = "01234567-89ab-4cde-8012-3456789abcde"
B = "11234567-89ab-4cde-8012-3456789abcde"
C = "21234567-89ab-4cde-8012-3456789abcde"
D = "D:\\"
E = "E:\\"
F = "F:\\"
FILE = "Games\\PS2\\Example.iso"


def snapshot(*rows, complete=True):
    return VolumeSnapshot(rows, complete=complete)


def test_guid_path_canonicalized_and_labels_not_identity():
    assert normalize_volume_id(A.upper()) == A
    assert normalize_volume_id("\\\\?\\Volume{" + A.upper() + "}\\") == A
    assert normalize_drive_root("d:\\") == D
    first = VolumeObservation(A, (D,), "Archive")
    second = VolumeObservation(B, (E,), "Archive")
    view = reconcile_volumes((), snapshot(first, second))
    assert view.status_for(A).known.label == view.status_for(B).known.label
    assert view.locate_path(D + FILE).volume_id == A
    assert view.locate_path(E + FILE).volume_id == B


def test_disconnect_reused_letter_and_reconnect_new_letter():
    first = reconcile_volumes((), snapshot(VolumeObservation(A, (D,), "Archive")))
    link = first.locate_path(D + FILE)
    assert link == ArchiveLocation(A, FILE)
    absent = reconcile_volumes(first.known_volumes, snapshot(VolumeObservation(B, (D,), "Archive")))
    assert absent.status_for(A).state is VolumeState.OFFLINE
    assert absent.status_for(A).known.last_roots == (D,)
    assert absent.status_for(A).current_roots == ()
    assert absent.resolve_candidates(link) == ()
    assert absent.locate_path(D + FILE).volume_id == B
    reconnected = reconcile_volumes(absent.known_volumes,
                                  snapshot(VolumeObservation(A, (F,), "Renamed"),
                                           VolumeObservation(B, (D,), "Archive")))
    assert reconnected.status_for(A).state is VolumeState.ONLINE
    assert reconnected.resolve_candidates(link) == (F + FILE,)
    assert reconnected.status_for(A).known.last_roots == (F,)
    assert first.resolve_candidates(link) == (D + FILE,)
    assert link.relative_path == FILE


def test_incomplete_snapshot_not_offline_and_no_resolution():
    first = reconcile_volumes((), snapshot(VolumeObservation(A, (D,)),
                                         VolumeObservation(B, (E,))))
    partial = reconcile_volumes(first.known_volumes,
                                snapshot(VolumeObservation(B, (E,)), complete=False))
    assert partial.status_for(A).state is VolumeState.UNKNOWN
    assert partial.status_for(A).known.last_roots == (D,)
    assert partial.status_for(B).state is VolumeState.ONLINE
    assert partial.resolve_candidates(ArchiveLocation(A, FILE)) == ()
    assert partial.resolve_candidates(ArchiveLocation(B, FILE)) == ()
    with pytest.raises(ValueError, match="Complete"):
        partial.locate_path(E + FILE)
    offline = reconcile_volumes(partial.known_volumes, snapshot())
    assert offline.status_for(A).state is VolumeState.OFFLINE
    assert offline.status_for(B).state is VolumeState.OFFLINE


def test_volume_observed_without_drive_letter_retains_history():
    first = reconcile_volumes((), snapshot(VolumeObservation(A, (D,), "Old")))
    unmounted = reconcile_volumes(first.known_volumes, snapshot(VolumeObservation(A, (), "New")))
    state = unmounted.status_for(A)
    assert state.state is VolumeState.NO_DRIVE_LETTER
    assert state.known.last_roots == (D,)
    assert state.known.label == "New"
    assert state.current_roots == ()
    assert unmounted.resolve_candidates(ArchiveLocation(A, FILE)) == ()
    with pytest.raises(ValueError, match="not present"):
        unmounted.locate_path(D + FILE)


def test_multiple_letters_preserved_without_guessing():
    view = reconcile_volumes((), snapshot(VolumeObservation(A, (F, D))))
    assert view.resolve_candidates(ArchiveLocation(A, FILE)) == (D + FILE, F + FILE)
    assert view.locate_path(F + FILE) == view.locate_path(D + FILE)
    assert view.status_for(C) is None
    assert view.resolve_candidates(ArchiveLocation(C, FILE)) == ()


@pytest.mark.parametrize("value", ["D:", "Archive", "", "00000000-0000-0000-0000-000000000000",
                                  "{01234567-89ab-4cde-8012-3456789abcde}", None])
def test_invalid_volume_identity(value):
    with pytest.raises(ValueError):
        normalize_volume_id(value)


@pytest.mark.parametrize("value", ["D:", "D:relative", "D:/", "D:\\folder\\", "\\\\server\\share\\", None])
def test_unsupported_mount_points(value):
    with pytest.raises(ValueError):
        normalize_drive_root(value)


@pytest.mark.parametrize("value", ["", ".", "..", "..\\escape.iso", "Games\\..\\escape.iso",
                                  "D:\\game.iso", "\\game.iso", "Games\\", "Games\\\\game.iso",
                                  "Games/game.iso", "game.iso:stream", "NUL.txt", "AUX",
                                  "Games\\COM1.iso", "game.iso.", "game.iso ", "a\x00.iso", None])
def test_unsafe_relative_paths(value):
    with pytest.raises(ValueError):
        ArchiveLocation(A, value)


def test_safe_relative_path_retains_case_and_unicode():
    assert normalize_relative_path("Games\\日本語\\A Game.iso") == "Games\\日本語\\A Game.iso"


def test_duplicate_or_conflicting_observations_rejected():
    with pytest.raises(ValueError, match="Duplicate drive root"):
        VolumeObservation(A, (D, "d:\\"))
    with pytest.raises(ValueError, match="volume identity"):
        snapshot(VolumeObservation(A, (D,)), VolumeObservation(A.upper(), (E,)))
    with pytest.raises(ValueError, match="multiple volumes"):
        snapshot(VolumeObservation(A, (D,)), VolumeObservation(B, ("d:\\",)))
    with pytest.raises(ValueError, match="known volume"):
        reconcile_volumes((KnownVolume(A), KnownVolume(A.upper())), snapshot())


def test_explicit_snapshot_and_immutable_collection_contract():
    with pytest.raises(ValueError, match="completeness"):
        VolumeSnapshot((), 1)
    with pytest.raises(ValueError, match="observations"):
        VolumeSnapshot([], True)
    with pytest.raises(ValueError, match="tuple"):
        VolumeObservation(A, [D])
    with pytest.raises(ValueError, match="known volumes"):
        reconcile_volumes([], snapshot())


def test_association_refuses_relative_unc_and_unknown_drive():
    view = reconcile_volumes((), snapshot(VolumeObservation(A, (D,))))
    for path in ("D:game.iso", "D:\\", "D:\\..\\game.iso", "\\\\server\\share\\game.iso", E + FILE):
        with pytest.raises(ValueError):
            view.locate_path(path)
