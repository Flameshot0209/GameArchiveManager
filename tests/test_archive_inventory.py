"""Synthetic inventory provider; never enumerate a real filesystem."""
from dataclasses import replace
import pytest

from game_archive_manager.library.archive_inventory import InventoryScope, inventory_archives
from game_archive_manager.library.archive_path_evidence import PathMetadata
from game_archive_manager.library.drive_identity import (
    VolumeObservation, VolumeSnapshot, reconcile_volumes,
)

A = "01234567-89ab-4cde-8012-3456789abcde"
B = "11234567-89ab-4cde-8012-3456789abcde"
D = "D:\\"
ROOT = D + "Archive"
SUB = ROOT + "\\PS2"
GAME = SUB + "\\Example.ISO"


def directory(fid, volume=A, reparse=False):
    return PathMetadata(volume, fid, "directory", reparse)


def file(fid, size=123, volume=A, reparse=False):
    return PathMetadata(volume, fid, "file", reparse, size, "stamp")


class Fake:
    def __init__(self):
        self.rows = {D: directory("drive"), ROOT: directory("root"),
                     SUB: directory("sub"), GAME: file("game"),
                     ROOT + "\\Notes.txt": file("notes"),
                     ROOT + "\\Portable.zip": file("portable", 50)}
        self.listings = {ROOT: ["PS2", "Notes.txt", "Portable.zip"], SUB: ["Example.ISO"]}
        self.calls = []
        self.counts = {}
        self.changes = {}
        self.volume = A
        self.closed = []

    def root_volume_id(self, root):
        self.calls.append(("root", root))
        return self.volume

    def inspect_component(self, path):
        self.calls.append(("inspect", path))
        self.counts[path] = self.counts.get(path, 0) + 1
        value = self.rows[path]
        if path in self.changes:
            threshold, changed = self.changes[path]
            if self.counts[path] >= threshold:
                value = changed
        if isinstance(value, Exception):
            raise value
        return value

    def children(self, directory):
        self.calls.append(("children", directory))
        try:
            for name in self.listings[directory]:
                if isinstance(name, Exception):
                    raise name
                yield name
        finally:
            self.closed.append(directory)


def view(volume=A, complete=True):
    return reconcile_volumes((), VolumeSnapshot((VolumeObservation(volume, (D,)),), complete))


def scope(**kwargs):
    return InventoryScope(ROOT, A, (".iso", ".zip"), **kwargs)


def scan(api, selection=None, current=None, authorized=True):
    return inventory_archives(current if current is not None else view(),
                              selection if selection is not None else scope(),
                              provider=api, authorized=authorized)


def test_complete_inventory_is_sorted_and_metadata_only():
    api = Fake()
    result = scan(api)
    assert result.complete and result.reviewable and not result.issues
    assert result.entries_seen == 4
    assert [e.observed_path for e in result.candidates] == [GAME, ROOT + "\\Portable.zip"]
    assert [e.size_bytes for e in result.candidates] == [123, 50]
    assert all(e.location.volume_id == A for e in result.candidates)
    assert all(not hasattr(e, "sha256") for e in result.candidates)
    assert api.closed == [SUB, ROOT]
    assert ("children", D) not in api.calls


@pytest.mark.parametrize("gate", [False, None, 1])
def test_authorization_precedes_provider_access(gate):
    api = Fake()
    with pytest.raises(PermissionError):
        scan(api, authorized=gate)
    assert not api.calls


@pytest.mark.parametrize("current", [view(B), view(complete=False)])
def test_wrong_or_incomplete_volume_refused_before_provider_access(current):
    api = Fake()
    with pytest.raises(ValueError):
        scan(api, current=current)
    assert not api.calls


@pytest.mark.parametrize("directory_path", [D, "D:Archive", "D:\\..\\Archive", "\\\\server\\share",
                                            "D:\\Archive\\", "D:\\NUL"])
def test_unsafe_scope(directory_path):
    with pytest.raises(ValueError):
        InventoryScope(directory_path, A, (".iso",))


@pytest.mark.parametrize("extensions", [(), (".iso", ".ISO"), ("iso",), ("*.iso",), [".iso"]])
def test_extension_contract(extensions):
    with pytest.raises(ValueError):
        InventoryScope(ROOT, A, extensions)


@pytest.mark.parametrize("kw", [{"max_entries": 0}, {"max_depth": 65},
                               {"max_candidates": True}, {"max_entries": 1000001}])
def test_limits_are_validated(kw):
    with pytest.raises(ValueError):
        scope(**kw)


@pytest.mark.parametrize("name", ["..", ".", "D:\\Other.iso", "sub\\escape.iso",
                                 "sub/escape.iso", "NUL.iso", "", "bad.iso:stream"])
def test_malformed_child_stops_before_inspection(name):
    api = Fake()
    api.listings[ROOT] = [name]
    result = scan(api)
    assert not result.reviewable and result.issues
    assert not result.candidates
    assert all(path in (D, ROOT) for _, path in api.calls)
    assert api.closed == [ROOT]


def test_duplicate_child_and_repeated_directory_identity_are_refused():
    api = Fake()
    api.listings[ROOT] = ["Portable.zip", "Portable.zip"]
    result = scan(api)
    assert not result.complete and "duplicate" in result.issues[0].reason
    assert len(result.candidates) == 1
    api = Fake()
    api.rows[SUB] = directory("root")
    result = scan(api)
    assert not result.complete and "Repeated directory identity" in result.issues[0].reason
    assert ("children", SUB) not in api.calls


@pytest.mark.parametrize("path", [ROOT, SUB, GAME])
def test_reparse_point_never_traversed(path):
    api = Fake()
    api.rows[path] = replace(api.rows[path], reparse_point=True)
    result = scan(api)
    assert not result.complete
    if path != GAME:
        assert ("children", path) not in api.calls
        assert ("inspect", GAME) not in api.calls
    assert not result.candidates


def test_cross_volume_and_wrong_root_stop_inventory():
    api = Fake()
    api.rows[SUB] = directory("sub", B)
    result = scan(api)
    assert not result.complete and ("children", SUB) not in api.calls
    api = Fake()
    api.volume = B
    assert not scan(api).complete
    assert api.calls == [("root", D)]


@pytest.mark.parametrize("limits,message", [
    ({"max_entries": 1}, "entry limit"),
    ({"max_candidates": 1}, "candidate limit"),
])
def test_bounded_partial_results(limits, message):
    api = Fake()
    result = scan(api, scope(**limits))
    assert not result.reviewable and message in result.issues[0].reason
    assert ROOT in api.closed


def test_depth_limit_stops_before_deeper_listing():
    api = Fake()
    deep = SUB + "\\Deep"
    api.rows[deep] = directory("deep")
    api.listings[SUB] = ["Deep"]
    result = scan(api, scope(max_depth=1))
    assert not result.complete and "depth limit" in result.issues[0].reason
    assert ("children", deep) not in api.calls


def test_exact_entry_and_candidate_budgets_can_complete():
    result = scan(Fake(), scope(max_entries=4, max_candidates=2))
    assert result.reviewable and result.entries_seen == 4


def test_listing_error_retains_only_diagnostic_candidates_and_closes_iterator():
    api = Fake()
    api.listings[ROOT] = ["Portable.zip", PermissionError("listing denied")]
    result = scan(api)
    assert not result.reviewable and len(result.candidates) == 1
    assert "listing denied" in result.issues[0].reason
    assert api.closed == [ROOT]


def test_changed_candidate_is_not_retained():
    api = Fake()
    api.changes[GAME] = (2, file("different"))
    result = scan(api)
    assert not result.complete and not result.candidates
    assert "changed" in result.issues[0].reason


def test_changed_parent_aborts_before_child_read():
    api = Fake()
    api.changes[ROOT] = (2, directory("replacement"))
    result = scan(api)
    assert not result.complete
    assert ("inspect", SUB) not in api.calls
    assert api.closed == [ROOT]


def test_hardlink_paths_retained_as_distinct_candidates_not_storage_totals():
    api = Fake()
    api.rows[ROOT + "\\Portable.zip"] = file("game")
    result = scan(api)
    assert result.reviewable
    a, b = result.candidates
    assert a.location != b.location
    assert a.physical_identity_candidate == b.physical_identity_candidate


def test_empty_directory_is_complete_not_an_error():
    api = Fake()
    api.listings[ROOT] = []
    result = scan(api)
    assert result.reviewable and result.entries_seen == 0 and not result.candidates
