"""Verification provenance against disposable library/association databases only."""
from contextlib import closing
from dataclasses import replace
import sqlite3

import pytest

from game_archive_manager.library.archive_association_review import ArchiveReviewSession
from game_archive_manager.library.archive_inventory import InventoryScope, inventory_archives
from game_archive_manager.library.archive_match_catalog import read_match_catalog
from game_archive_manager.library.archive_path_evidence import PathMetadata
from game_archive_manager.library.archive_storage_accounting import AccountingRequest
from game_archive_manager.library.archive_verification_provenance import report_archive_verification
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.drive_identity import VolumeObservation, VolumeSnapshot, reconcile_volumes
from game_archive_manager.library.package_database import _create_tables
from game_archive_manager.library.persistent_archive_associations import PersistentArchiveAssociations

VOL = "01234567-89ab-4cde-8012-3456789abcde"
SCOPE = InventoryScope("D:\\Archive", VOL, (".iso",))
STAMP = "2020-01-01T00:00:00+00:00"
DIGEST = "a" * 64


class Provider:
    def __init__(self, name="Game.iso"):
        self.name = name
        self.present = True
        self.size = 12
        self.calls = []

    def root_volume_id(self, root):
        return VOL

    def children(self, directory):
        self.calls.append(directory)
        if self.present:
            yield self.name

    def inspect_component(self, path):
        if path in ("D:\\", SCOPE.directory):
            return PathMetadata(VOL, path, "directory", False)
        assert path == SCOPE.directory + "\\" + self.name
        return PathMetadata(VOL, "file", "file", False, self.size, "token")


def view():
    return reconcile_volumes((), VolumeSnapshot((VolumeObservation(VOL, ("D:\\",)),), True))


@pytest.fixture
def fixture(tmp_path):
    path = tmp_path.resolve() / "Library.sqlite3"
    lib = LibraryDatabase(path)
    lib.initialize()
    gid = lib.create_game("Game", "PS2")
    vid = lib.list_versions(gid)[0]["id"]
    other = lib.create_game("Other", "PS2")
    other_vid = lib.list_versions(other)[0]["id"]
    store = PersistentArchiveAssociations.create(tmp_path.resolve(), path, "synthetic-provenance",
                                                development_mode=True)
    yield store, vid, other_vid
    store.close()


def execute(store, sql, args=()):
    with closing(sqlite3.connect(store.store.library_path)) as db, db:
        db.execute(sql, args)


def register(store, provider):
    current = view()
    inv = inventory_archives(current, SCOPE, provider=provider, authorized=True)
    session = ArchiveReviewSession(inv, read_match_catalog(store.store.library_path), platform="PS2")
    item = session.items[0]
    session.approve(item.match.archive.observed_path, item.match.suggestions[0].target,
                    reason="Synthetic review", confirmed=True)
    store.confirm(store.preview(session), view=current, provider=provider,
                  inventory_authorized=True, confirmed=True)


def historical(store, vid, *, path="D:\\Archive\\Game.iso", size=12, matched=None, digest=DIGEST):
    DigitalArchive(store.store.library_path).initialize()
    execute(store, "INSERT INTO digital_records(version_id,origin,file_path,size_bytes,sha256,verified_at,hash_matched) "
        "VALUES (?,'application',?,?,?,?,?)", (vid, path, size, digest, STAMP, matched))
    execute(store, "INSERT INTO digital_events(version_id,origin,recorded_at,file_path,size_bytes,sha256,hash_matched) "
        "VALUES (?,'application',?,?,?,?,?)", (vid, STAMP, path, size, digest, matched))


def report(store, provider=None):
    return report_archive_verification(store, view=view(),
        requests=() if provider is None else (AccountingRequest(SCOPE, provider),),
        inventory_authorized=True)


def test_absent_and_empty_modules_not_verification(fixture):
    store, vid, _ = fixture
    p = Provider()
    register(store, p)
    r = report(store, p)
    assert not r.records_available and not r.events_available
    assert r.accounting.complete and not r.current_content_verified
    row = r.locations[0].versions[0]
    assert row.version_id == vid and row.consistency == "module_unavailable"
    assert row.record is None and not row.events
    DigitalArchive(store.store.library_path).initialize()
    r = report(store, p)
    assert r.records_available and r.events_available
    assert r.locations[0].versions[0].consistency == "no_history"


def test_imported_assertion_remains_separate_from_located(fixture):
    store, vid, _ = fixture
    p = Provider()
    register(store, p)
    digital = DigitalArchive(store.store.library_path)
    digital.initialize()
    digital.mark_imported_verified(vid)
    row = report(store, p).locations[0].versions[0]
    assert row.record.check.kind == "imported_assertion"
    assert row.record.check.sha256 is None
    assert row.association == "imported_assertion_only"
    assert row.consistency == "record_event_agree"


@pytest.mark.parametrize("matched,kind", [
    (None, "historical_digest"), (1, "historical_expected_hash_match"),
    (0, "historical_expected_hash_mismatch"),
])
def test_historical_hash_kind_never_current_verification(fixture, matched, kind):
    store, vid, _ = fixture
    p = Provider()
    register(store, p)
    historical(store, vid, matched=matched)
    before = store.store.path.read_bytes(), store.store.library_path.read_bytes()
    r = report(store, p)
    row = r.locations[0].versions[0]
    assert row.record.check.kind == row.events[0].check.kind == kind
    assert row.association == "historical_path_size_agree_only"
    assert row.consistency == "record_event_agree"
    assert not r.current_content_verified
    assert (store.store.path.read_bytes(), store.store.library_path.read_bytes()) == before


@pytest.mark.parametrize("path,size,expected", [
    ("E:\\Archive\\Game.iso", 12, "historical_path_differs"),
    ("D:\\Archive\\Game.iso", 13, "historical_size_differs"),
    ("relative.iso", 12, "historical_path_not_comparable"),
    ("D:\\Archive\\game.iso", 12, "historical_path_differs"),
])
def test_historical_path_and_size_comparison_is_lexical_only(fixture, path, size, expected):
    store, vid, _ = fixture
    p = Provider()
    register(store, p)
    historical(store, vid, path=path, size=size)
    assert report(store, p).locations[0].versions[0].association == expected


def test_missing_changed_and_unscanned_archives_keep_history(fixture):
    store, vid, _ = fixture
    p = Provider()
    register(store, p)
    historical(store, vid, matched=1)
    for request, state in ((None, "not_scanned"), (p, "not_observed"), (p, "changed")):
        p.present = state != "not_observed"
        p.size = 13 if state == "changed" else 12
        r = report(store, request)
        assert r.locations[0].archive.status == state
        row = r.locations[0].versions[0]
        assert row.record.check.kind == "historical_expected_hash_match"
        assert row.association == "archive_not_located"
        assert not r.current_content_verified


def test_package_member_history_never_promotes_package_hash(fixture):
    store, vid, other = fixture
    with closing(sqlite3.connect(store.store.library_path)) as db, db:
        _create_tables(db)
        db.execute("INSERT INTO archive_packages VALUES ('p','Collection','PS2','explicit_column_c','unknown','fixture','source.csv','[]')")
        for i, member in enumerate((vid, other)):
            db.execute("INSERT INTO archive_package_members VALUES ('p',?,?, '')", (member, i+1))
    p = Provider("Collection.iso")
    register(store, p)
    historical(store, vid, path="D:\\Archive\\Collection.iso", matched=1)
    r = report(store, p)
    assert r.locations[0].archive.target.kind == "package"
    assert {x.version_id for x in r.locations[0].versions} == {vid, other}
    assert all(x.association == "member_history_only" for x in r.locations[0].versions)
    assert not r.current_content_verified


@pytest.mark.parametrize("sql,expected", [
    ("DELETE FROM digital_events", "event_missing"),
    ("DELETE FROM digital_records", "record_missing"),
    ("UPDATE digital_events SET sha256='" + "b"*64 + "'", "record_event_conflict"),
    ("UPDATE digital_events SET recorded_at='2021-01-01T00:00:00+00:00'", "record_event_conflict"),
    ("DROP TABLE digital_events", "module_unavailable"),
])
def test_history_inconsistency_explicit(fixture, sql, expected):
    store, vid, _ = fixture
    p = Provider()
    register(store, p)
    historical(store, vid)
    execute(store, sql)
    r = report(store, p)
    assert r.locations[0].versions[0].consistency == expected
    assert not r.current_content_verified


@pytest.mark.parametrize("sql,reason", [
    ("UPDATE digital_records SET sha256='bad'", "Invalid historical"),
    ("UPDATE digital_events SET hash_matched=2", "Invalid historical"),
    ("UPDATE digital_records SET verified_at='yesterday'", "timestamp"),
    ("UPDATE digital_events SET version_id='unknown'", "orphaned"),
    ("UPDATE digital_records SET version_id='unknown'", "Orphaned"),
])
def test_malformed_records_refuse_without_writes(fixture, sql, reason):
    store, vid, _ = fixture
    p = Provider()
    register(store, p)
    historical(store, vid)
    execute(store, sql)
    before = store.store.library_path.read_bytes()
    with pytest.raises(ValueError, match=reason):
        report(store, p)
    assert store.store.library_path.read_bytes() == before


def test_missing_registered_version_remains_historical(fixture):
    store, vid, _ = fixture
    p = Provider()
    register(store, p)
    execute(store, "DELETE FROM game_versions WHERE id=?", (vid,))
    row = report(store, p).locations[0].versions[0]
    assert not row.version_exists and row.consistency == row.association == "version_missing"


def test_gate_before_provider_access(fixture):
    store, _, _ = fixture
    p = Provider()
    with pytest.raises(PermissionError):
        report_archive_verification(store, view=view(), requests=(AccountingRequest(SCOPE, p),),
                                    inventory_authorized=1)
    assert not p.calls


def test_incompatible_optional_table_refused(fixture):
    store, _, _ = fixture
    execute(store, "CREATE VIEW digital_records AS SELECT id FROM games")
    with pytest.raises(ValueError, match="ordinary verification table"):
        report(store)


def test_all_events_preserved_in_id_order(fixture):
    store, vid, _ = fixture
    p = Provider()
    register(store, p)
    digital = DigitalArchive(store.store.library_path)
    digital.initialize()
    digital.mark_imported_verified(vid)
    execute(store, "UPDATE digital_records SET origin='application',file_path=?,size_bytes=12,sha256=?,verified_at=?,hash_matched=1 "
                   "WHERE version_id=?", ("D:\\Archive\\Game.iso", DIGEST, STAMP, vid))
    execute(store, "INSERT INTO digital_events(version_id,origin,recorded_at,file_path,size_bytes,sha256,hash_matched) "
                   "VALUES (?,'application',?,'D:\\Archive\\Game.iso',12,?,1)", (vid, STAMP, DIGEST))
    row = report(store, p).locations[0].versions[0]
    assert [e.check.kind for e in row.events] == ["imported_assertion", "historical_expected_hash_match"]
    assert row.consistency == "record_event_agree"
