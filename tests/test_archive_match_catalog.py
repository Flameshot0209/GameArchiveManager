"""Disposable Master Library snapshots; no actual game archive access."""
from contextlib import closing
import sqlite3

import pytest

from game_archive_manager.library.archive_inventory import ArchiveInventory, InventoryScope
from game_archive_manager.library.archive_match_catalog import read_match_catalog, match_library_inventory
from game_archive_manager.library.archive_path_evidence import LocatedArchiveEvidence
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.drive_identity import ArchiveLocation
from game_archive_manager.library.package_database import _create_tables

VOL = "01234567-89ab-4cde-8012-3456789abcde"


def execute(path, sql, args=()):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(sql, args)


def aliases(path):
    execute(path, """CREATE TABLE game_title_aliases (
        id TEXT PRIMARY KEY,
        game_id TEXT NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
        source_title TEXT NOT NULL COLLATE NOCASE,
        platform TEXT NOT NULL DEFAULT '' COLLATE NOCASE,
        created_at TEXT NOT NULL,
        UNIQUE(source_title,platform)
    )""")


def package_tables(path):
    with closing(sqlite3.connect(path)) as db, db:
        _create_tables(db)


def package(path, members, platform="PS2"):
    package_tables(path)
    execute(path, """INSERT INTO archive_packages VALUES
        ('p','Collection',?,'explicit_column_c','unknown','fixture','source.csv','[]')""",
        (platform,))
    for i, vid in enumerate(members):
        execute(path, "INSERT INTO archive_package_members VALUES ('p',?,?, '')", (vid, i+1))


@pytest.fixture
def library(tmp_path):
    path = tmp_path / "Library with spaces #1.sqlite3"
    lib = LibraryDatabase(path)
    lib.initialize()
    gid = lib.create_game("Game One", "PS2")
    vid = lib.list_versions(gid)[0]["id"]
    special = lib.add_version(gid, "PS2", "Special Edition")
    portable = lib.add_version(gid, "PSP")
    second = lib.create_game("Game Two", "PS2")
    second_vid = lib.list_versions(second)[0]["id"]
    return path, gid, vid, special, portable, second, second_vid


def inventory(*names):
    scope = InventoryScope("D:\\Archive", VOL, (".iso",))
    entries = []
    for i, name in enumerate(names):
        rel = "Archive\\" + name
        entries.append(LocatedArchiveEvidence(ArchiveLocation(VOL, rel),
                       "D:\\" + rel, str(i), 123, "stamp"))
    return ArchiveInventory(scope, tuple(entries), (), len(entries), True)


def test_all_versions_and_missing_optional_modules(library):
    path, gid, vid, special, portable, second, second_vid = library
    before = path.read_bytes()
    result = read_match_catalog(path)
    assert not result.aliases_available and not result.packages_available
    assert not result.unversioned_game_ids and not result.unmatchable_aliases
    assert not result.catalog.aliases and not result.catalog.packages
    versions = {v.version_id: v for v in result.catalog.versions}
    assert set(versions) == {vid, special, portable, second_vid}
    assert versions[special].edition == "Special Edition"
    assert versions[portable].game_id == gid
    assert versions[portable].platform == "PSP"
    assert path.read_bytes() == before
    assert read_match_catalog(path) == result


def test_present_empty_optional_modules(library):
    path = library[0]
    aliases(path)
    package_tables(path)
    before = path.read_bytes()
    result = read_match_catalog(path)
    assert result.aliases_available and result.packages_available
    assert not result.catalog.aliases and not result.catalog.packages
    assert path.read_bytes() == before


def test_end_to_end_scoped_alias_editions_and_package(library):
    path, gid, vid, special, portable, _, second_vid = library
    aliases(path)
    execute(path, "INSERT INTO game_title_aliases VALUES ('a',?,'Old Game','PS2','date')", (gid,))
    package(path, (vid, second_vid))
    before = path.read_bytes()
    result = match_library_inventory(path, inventory("Old Game.iso", "Game One (Special Edition).iso",
        "Collection.iso", "Missing.iso"), platform="PS2")
    matches = {m.filename: m for m in result.report.matches}
    assert matches["Old Game.iso"].status == "ambiguous"
    assert {s.target.target_id for s in matches["Old Game.iso"].suggestions} == {vid, special}
    assert matches["Game One (Special Edition).iso"].suggestions[0].target.target_id == special
    target = matches["Collection.iso"].suggestions[0].target
    assert target.kind == "package" and target.target_id == "p"
    assert set(target.member_version_ids) == {vid, second_vid}
    assert matches["Missing.iso"].status == "unmatched"
    psp = match_library_inventory(path, inventory("Old Game.iso", "Game One.iso", "Collection.iso"),
                                  platform="PSP")
    rows = {m.filename: m for m in psp.report.matches}
    assert rows["Old Game.iso"].status == rows["Collection.iso"].status == "unmatched"
    assert rows["Game One.iso"].suggestions[0].target.target_id == portable
    assert path.read_bytes() == before


def test_unversioned_games_and_aliases_are_explicit_diagnostics(library):
    path = library[0]
    execute(path, "INSERT INTO games VALUES ('empty','No Versions')")
    aliases(path)
    execute(path, "INSERT INTO game_title_aliases VALUES ('a','empty','Old Name','','date')")
    result = read_match_catalog(path)
    assert result.unversioned_game_ids == ("empty",)
    assert result.unmatchable_aliases[0].game_id == "empty"
    assert not result.catalog.aliases
    report = match_library_inventory(path, inventory("Old Name.iso"), platform="PS2").report
    assert report.matches[0].status == "unmatched"


def test_missing_database_not_created(tmp_path):
    missing = tmp_path / "missing.sqlite"
    with pytest.raises(FileNotFoundError):
        read_match_catalog(missing)
    assert not missing.exists()
    with pytest.raises(ValueError, match="regular"):
        read_match_catalog(tmp_path)


def test_wrong_schema_version(library):
    path = library[0]
    execute(path, "PRAGMA user_version=2")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="schema v1"):
        read_match_catalog(path)
    assert path.read_bytes() == before


@pytest.mark.parametrize("sql,reason", [
    ("DROP TABLE game_versions", "missing"),
    ("ALTER TABLE game_versions RENAME COLUMN edition TO unexpected", "Incompatible"),
    ("INSERT INTO game_versions VALUES ('orphan','unknown','PS2','',0)", "Orphaned"),
    ("INSERT INTO games VALUES ('','Invalid')", "stable ID"),
    ("UPDATE games SET title=' '", "game title"),
    ("UPDATE game_versions SET platform=' '", "platform"),
])
def test_invalid_core_fails_without_writing(library, sql, reason):
    path = library[0]
    execute(path, sql)
    before = path.read_bytes()
    with pytest.raises(ValueError, match=reason):
        read_match_catalog(path)
    assert path.read_bytes() == before


def test_duplicate_preferred_version_refused(library):
    path, gid, *_ = library
    execute(path, "DROP INDEX one_preferred_version")
    execute(path, "UPDATE game_versions SET is_preferred=1 WHERE game_id=?", (gid,))
    with pytest.raises(ValueError, match="preferred"):
        read_match_catalog(path)


@pytest.mark.parametrize("sql", [
    "CREATE TABLE game_title_aliases (id TEXT)",
    "CREATE VIEW game_title_aliases AS SELECT id FROM games",
])
def test_foreign_alias_structure_refused(library, sql):
    path = library[0]
    execute(path, sql)
    with pytest.raises(ValueError, match="alias table"):
        read_match_catalog(path)


def test_orphaned_alias_refused(library):
    path = library[0]
    aliases(path)
    execute(path, "INSERT INTO game_title_aliases VALUES ('a','unknown','Name','','date')")
    with pytest.raises(ValueError, match="alias ownership"):
        read_match_catalog(path)


def test_partial_package_schema_refused(library):
    path = library[0]
    package_tables(path)
    execute(path, "DROP TABLE archive_package_members")
    with pytest.raises(ValueError, match="Incomplete package"):
        read_match_catalog(path)


def test_foreign_package_table_refused(library):
    path = library[0]
    execute(path, "CREATE TABLE archive_packages (id TEXT PRIMARY KEY)")
    with pytest.raises(ValueError, match="Incompatible catalog table"):
        read_match_catalog(path)


@pytest.mark.parametrize("members,platform,reason", [
    ((), "PS2", "membership is required"),
    (("unknown",), "PS2", "Orphaned"),
    (("portable",), "PS2", "cross-platform"),
])
def test_invalid_package_membership(library, members, platform, reason):
    path, _, _, _, portable, *_ = library
    package(path, tuple(portable if v == "portable" else v for v in members), platform)
    before = path.read_bytes()
    with pytest.raises(ValueError, match=reason):
        read_match_catalog(path)
    assert path.read_bytes() == before


def test_catalog_refresh_reflects_changes_without_mutating_prior_snapshot(library):
    path, gid, vid, *_ = library
    first = read_match_catalog(path)
    execute(path, "UPDATE games SET title='Renamed' WHERE id=?", (gid,))
    second = read_match_catalog(path)
    assert next(v for v in first.catalog.versions if v.version_id == vid).title == "Game One"
    assert next(v for v in second.catalog.versions if v.version_id == vid).title == "Renamed"
    assert first != second


def test_read_only_connection_and_single_transaction(library, monkeypatch):
    import game_archive_manager.library.archive_match_catalog as module
    path = library[0]
    original_connect = sqlite3.connect
    traces = []
    def connect(database, *args, **kwargs):
        assert database.endswith("?mode=ro") and kwargs["uri"] is True
        connection = original_connect(database, *args, **kwargs)
        connection.set_trace_callback(traces.append)
        return connection
    monkeypatch.setattr(module.sqlite3, "connect", connect)
    read_match_catalog(path)
    assert traces.count("BEGIN") == traces.count("ROLLBACK") == 1
    assert "PRAGMA query_only=ON" in traces
    assert not any(s.upper().startswith(("CREATE ", "INSERT ", "UPDATE ", "DELETE ", "ALTER "))
                   for s in traces)
