"""Storage accounting on disposable libraries, fake providers and native fixtures."""
from contextlib import closing
from dataclasses import replace
import os
import sqlite3
import sys

import pytest

from game_archive_manager.library.archive_association_review import ArchiveReviewSession
from game_archive_manager.library.archive_inventory import InventoryScope, inventory_archives
from game_archive_manager.library.archive_match_catalog import read_match_catalog
from game_archive_manager.library.archive_path_evidence import PathMetadata
from game_archive_manager.library.archive_storage_accounting import AccountingRequest, account_archive_storage
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.drive_identity import VolumeObservation, VolumeSnapshot, reconcile_volumes
from game_archive_manager.library.package_database import _create_tables
from game_archive_manager.library.persistent_archive_associations import PersistentArchiveAssociations
from game_archive_manager.library.windows_archive_inventory import _NativeInventoryApi, inventory_windows_archives

A = "01234567-89ab-4cde-8012-3456789abcde"
B = "11234567-89ab-4cde-8012-3456789abcde"
SCOPE = InventoryScope("D:\\Archive", A, (".iso", ".zip"))
OTHER = InventoryScope("E:\\Archive", B, (".iso", ".zip"))


class Provider:
    def __init__(self, scope=SCOPE, files=None):
        self.scope = scope
        self.files = dict(files if files is not None else {"Game.iso": ("f", 12, "stamp")})
        self.calls = []
        self.failure = None

    def root_volume_id(self, root):
        self.calls.append(("root", root))
        return self.scope.volume_id

    def children(self, directory):
        self.calls.append(("children", directory))
        yield from self.files
        if self.failure:
            raise OSError(self.failure)

    def inspect_component(self, path):
        self.calls.append(("inspect", path))
        if path in (self.scope.directory[:3], self.scope.directory):
            return PathMetadata(self.scope.volume_id, path, "directory", False)
        fid, size, token = self.files[path.rsplit("\\", 1)[-1]]
        return PathMetadata(self.scope.volume_id, fid, "file", False, size, token)


def view(*observations, complete=True):
    return reconcile_volumes((), VolumeSnapshot(observations or (
        VolumeObservation(A, ("D:\\",)), VolumeObservation(B, ("E:\\",))), complete))


@pytest.fixture
def store(tmp_path):
    path = tmp_path.resolve() / "Library.sqlite3"
    lib = LibraryDatabase(path)
    lib.initialize()
    lib.create_game("Game", "PS2")
    lib.create_game("Other", "PS2")
    service = PersistentArchiveAssociations.create(tmp_path.resolve(), path, "synthetic-accounting",
                                                    development_mode=True)
    yield service
    service.close()


def register(store, provider, scope=SCOPE, current=None):
    current = view() if current is None else current
    inv = (inventory_archives(current, scope, provider=provider, authorized=True)
           if provider is not None else inventory_windows_archives(current, scope, native_inventory_authorized=True))
    session = ArchiveReviewSession(inv, read_match_catalog(store.store.library_path), platform="PS2")
    for item in session.items:
        path = item.match.archive.observed_path
        if item.match.suggestions:
            session.approve(path, item.match.suggestions[0].target, reason="Fixture review", confirmed=True)
        else:
            session.skip(path, reason="Unmatched")
    return store.confirm(store.preview(session), view=current, provider=provider,
                         inventory_authorized=True, confirmed=True)


def report(store, *providers, current=None):
    return account_archive_storage(store, view=view() if current is None else current,
        requests=tuple(AccountingRequest(p.scope, p) for p in providers), inventory_authorized=True)


def test_shared_paths_count_once_and_independent_equal_size_files_count_separately(store):
    p = Provider(files={"Game.iso": ("shared", 12, "stamp"),
                        "Game.zip": ("shared", 12, "stamp"),
                        "Other.iso": ("other", 12, "stamp"),
                        "Unknown.iso": ("unregistered", 500, "stamp")})
    register(store, p)
    register(store, p)
    before = store.store.path.read_bytes(), store.store.library_path.read_bytes()
    p.calls.clear()
    r = report(store, p)
    assert ("children", SCOPE.directory) in p.calls
    assert r.complete and r.history_revision == 2
    assert r.observed_paths == 3 and r.observed_unique_files == 2
    assert r.observed_logical_bytes == r.historical_logical_bytes == 24
    assert len(r.observed_version_ids) == 2
    assert r.volumes[0].registered_paths == 3
    assert (store.store.path.read_bytes(), store.store.library_path.read_bytes()) == before


def test_no_scan_does_not_count_historical_files_as_current(store):
    register(store, Provider())
    r = report(store)
    assert not r.complete and r.historical_logical_bytes == 12
    assert r.observed_logical_bytes == r.observed_unique_files == 0
    assert r.locations[0].status == "not_scanned"


def test_missing_file_and_incomplete_scope_are_distinct(store):
    register(store, Provider())
    p = Provider(files={})
    r = report(store, p)
    assert r.locations[0].status == "not_observed" and not r.complete
    p.failure = "listing denied"
    r = report(store, p)
    assert r.locations[0].status == "incomplete_inventory"
    assert r.inventories[0].issues and r.observed_logical_bytes == 0


def test_partial_candidates_never_count(store):
    p = Provider()
    register(store, p)
    p.failure = "late listing error"
    r = report(store, p)
    assert len(r.inventories[0].candidates) == 1
    assert r.observed_unique_files == 0 and not r.complete


@pytest.mark.parametrize("changed", [("new", 12, "stamp"), ("f", 13, "stamp"), ("f", 12, "later")])
def test_changed_identity_size_or_token_not_counted(store, changed):
    p = Provider()
    register(store, p)
    p.files["Game.iso"] = changed
    r = report(store, p)
    assert r.locations[0].status == "changed"
    assert r.observed_logical_bytes == 0 and r.historical_logical_bytes == 12


def test_changed_alias_blocks_other_approved_alias(store):
    p = Provider(files={"Game.iso": ("shared", 12, "stamp"), "Game.zip": ("shared", 12, "stamp")})
    register(store, p)
    p.files["Game.zip"] = ("replacement", 12, "stamp")
    r = report(store, p)
    assert {x.status for x in r.locations} == {"changed", "conflicting"}
    assert r.observed_unique_files == 0


def test_unregistered_alias_with_inconsistent_metadata_blocks_count(store):
    p = Provider()
    register(store, p)
    p.files["Unknown.iso"] = ("f", 99, "stamp")
    r = report(store, p)
    assert r.locations[0].status == "conflicting" and r.observed_logical_bytes == 0


def test_missing_alias_does_not_erase_observed_shared_file(store):
    p = Provider(files={"Game.iso": ("shared", 12, "stamp"), "Game.zip": ("shared", 12, "stamp")})
    register(store, p)
    del p.files["Game.zip"]
    r = report(store, p)
    assert not r.complete and r.observed_paths == r.observed_unique_files == 1
    assert r.observed_logical_bytes == r.historical_logical_bytes == 12


def test_volume_guid_not_drive_letter_or_file_id_alone(store):
    p, q = Provider(), Provider(OTHER)
    register(store, p)
    register(store, q, OTHER)
    r = report(store, p, q)
    assert r.complete and r.observed_unique_files == 2 and r.observed_logical_bytes == 24
    assert {v.volume_id for v in r.volumes} == {A, B}
    # D: is now reused by B; the historical A path is not rebound.
    reassigned = replace(OTHER, directory="D:\\Archive")
    r = report(store, Provider(reassigned), current=view(VolumeObservation(B, ("D:\\",))))
    assert r.observed_unique_files == 1 and r.observed_logical_bytes == 12
    assert {x.location.volume_id: x.status for x in r.locations} == {A: "not_scanned", B: "located"}


def test_overlapping_scopes_same_observation_not_double_counted(store):
    p = Provider()
    register(store, p)
    another = Provider(replace(SCOPE, max_entries=50))
    r = report(store, p, another)
    assert r.complete and r.observed_paths == 1 and r.observed_logical_bytes == 12


def test_overlapping_scope_disagreement_refused(store):
    p = Provider()
    register(store, p)
    q = Provider(replace(SCOPE, max_entries=50), files={})
    r = report(store, p, q)
    assert r.locations[0].status == "conflicting" and r.observed_logical_bytes == 0


def test_extension_scope_is_not_evidence_of_absence(store):
    register(store, Provider())
    r = report(store, Provider(replace(SCOPE, extensions=(".zip",))))
    assert r.locations[0].status == "not_scanned"


def test_explicit_scope_and_authorization_precede_scan(store):
    p = Provider()
    request = AccountingRequest(SCOPE, p)
    with pytest.raises(PermissionError):
        account_archive_storage(store, view=view(), requests=(request,), inventory_authorized=1)
    with pytest.raises(ValueError, match="Duplicate"):
        report(store, p, p)
    with pytest.raises(ValueError):
        report(store, p, current=view(complete=False))
    assert not p.calls


def test_empty_history_does_not_count_unregistered_files(store):
    r = report(store, Provider())
    assert r.complete and r.observed_logical_bytes == 0 and not r.locations


def test_package_members_are_coverage_not_multiple_file_sizes(store):
    catalog = read_match_catalog(store.store.library_path)
    ids = tuple(v.version_id for v in catalog.catalog.versions)
    with closing(sqlite3.connect(store.store.library_path)) as db, db:
        _create_tables(db)
        db.execute("INSERT INTO archive_packages VALUES ('p','Collection','PS2','explicit_column_c','unknown','fixture','source.csv','[]')")
        for i, vid in enumerate(ids):
            db.execute("INSERT INTO archive_package_members VALUES ('p',?,?, '')", (vid, i+1))
    p = Provider(files={"Collection.iso": ("package", 400, "stamp")})
    register(store, p)
    r = report(store, p)
    assert r.observed_unique_files == 1 and r.observed_logical_bytes == 400
    assert r.observed_version_ids == tuple(sorted(ids))


def test_changed_history_during_refresh_refuses_report(store, monkeypatch):
    p = Provider()
    register(store, p)
    original = store._refresh
    def refresh(*args):
        result = original(*args)
        with closing(sqlite3.connect(store.store.path)) as db, db:
            db.execute("UPDATE review_history SET recorded_at='2020-01-01T00:00:00+00:00'")
        return result
    monkeypatch.setattr(store, "_refresh", refresh)
    with pytest.raises(ValueError, match="history changed"):
        report(store, p)


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows fixture only")
def test_native_hardlink_accounting_on_temporary_files(store):
    folder = store.store.fixture_root / "SyntheticArchives"
    folder.mkdir()
    first = folder / "Game.iso"
    first.write_bytes(b"synthetic")
    os.link(first, folder / "Game.zip")
    (folder / "Other.iso").write_bytes(b"synthetic")
    api = _NativeInventoryApi()
    mode = api.begin()
    try:
        root = str(folder)[:3].upper()
        volume = api.root_volume_id(root)
    finally:
        api.end(mode)
    current = view(VolumeObservation(volume, (root,)))
    scope = InventoryScope(str(folder), volume, (".iso", ".zip"))
    register(store, None, scope, current)
    r = account_archive_storage(store, view=current, requests=(AccountingRequest(scope),),
                                inventory_authorized=True)
    assert r.complete and r.observed_paths == 3 and r.observed_unique_files == 2
    assert r.observed_logical_bytes == 18
    assert first.read_bytes() == b"synthetic"
