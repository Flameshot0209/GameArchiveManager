"""Read-only SQLite-to-grid integration, using genuine library service APIs."""

import sqlite3
from pathlib import Path

import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.grid_adapter import LibraryGridAdapter


@pytest.fixture
def library(tmp_path):
    path = tmp_path / "library.sqlite3"
    core = LibraryDatabase(path)
    core.initialize()
    physical = PhysicalCollection(path)
    physical.initialize()
    digital = DigitalArchive(path)
    digital.initialize()
    return core, physical, digital, path


def _first_version(db, game_id):
    return db.list_versions(game_id)[0]["id"]


def test_empty_library(library):
    *_, path = library
    assert LibraryGridAdapter(path).load() == []


def test_one_logical_game_and_preferred_console(library):
    core, _, _, path = library
    gid = core.create_game("Example Adventure", "PS2")
    result = LibraryGridAdapter(path).load()
    assert len(result) == 1
    assert result[0]["id"] == gid
    assert result[0]["title"] == "Example Adventure"
    assert result[0]["preferred_platform"] == "PS2"
    assert result[0]["versions"][0]["is_preferred"] is True


def test_console_versions_nested_under_single_game(library):
    core, _, _, path = library
    gid = core.create_game("Example Adventure", "PS2")
    other_id = core.add_version(gid, "GameCube", "Collector's Edition")
    result = LibraryGridAdapter(path).load()
    assert len(result) == 1
    assert len(result[0]["versions"]) == 2
    assert result[0]["versions"][1]["id"] == other_id
    assert result[0]["versions"][1]["edition"] == "Collector's Edition"


def test_switching_preferred_console_is_reflected(library):
    core, _, _, path = library
    gid = core.create_game("Example Game", "PS2")
    other = core.add_version(gid, "GameCube")
    core.set_preferred_version(gid, other)
    row = LibraryGridAdapter(path).load()[0]
    assert row["preferred_platform"] == "GameCube"
    assert next(v for v in row["versions"] if v["id"] == other)["is_preferred"]


def test_distinct_games_with_identical_titles_remain_distinct(library):
    core, _, _, path = library
    left = core.create_game("Example Game", "PS2")
    right = core.create_game("Example Game", "PSP")
    result = LibraryGridAdapter(path).load()
    assert len(result) == 2
    assert {r["id"] for r in result} == {left, right}


def test_physical_copy_totals_are_per_version(library):
    core, physical, _, path = library
    gid = core.create_game("Example Game", "PS2")
    ps2 = _first_version(core, gid)
    gc = core.add_version(gid, "GameCube")
    physical.set_copies(ps2, "Me", 2)
    physical.set_copies(ps2, "Papi", 1)
    physical.set_copies(gc, "Me", 4)
    v = {row["platform"]: row for row in LibraryGridAdapter(path).load()[0]["versions"]}
    assert v["PS2"]["physical_copies"] == 3
    assert v["GameCube"]["physical_copies"] == 4
    assert {o["owner"] for o in v["PS2"]["physical_owners"]} == {"Me", "Papi"}


def test_imported_verification_preserves_unknown_metadata(library):
    core, _, digital, path = library
    gid = core.create_game("Example Game", "PS2")
    version_id = _first_version(core, gid)
    digital.mark_imported_verified(version_id)
    v = LibraryGridAdapter(path).load()[0]["versions"][0]
    assert v["verified"] is True
    assert v["origin"] == "import"
    assert v["file_path"] is None
    assert v["sha256"] is None
    assert v["size_bytes"] is None


def test_application_verification_records_real_file_metadata(library, tmp_path):
    core, _, digital, path = library
    gid = core.create_game("Example Game", "PS2")
    version_id = _first_version(core, gid)
    payload = tmp_path / "sample.iso"
    payload.write_bytes(b"example-archive")
    digital.verify_file(version_id, payload)
    v = LibraryGridAdapter(path).load()[0]["versions"][0]
    assert v["verified"] is True
    assert v["origin"] == "application"
    assert v["size_bytes"] == len(b"example-archive")
    assert v["file_path"] == str(payload.resolve())
    assert len(v["sha256"]) == 64
    assert v["verified_at"] is not None
    assert v["hash_matched"] is None


def test_offline_archive_does_not_revoke_verified(library, tmp_path):
    core, _, digital, path = library
    gid = core.create_game("Example Game", "PS2")
    version_id = _first_version(core, gid)
    payload = tmp_path / "sample.iso"
    payload.write_bytes(b"example-archive")
    digital.verify_file(version_id, payload)
    payload.unlink()
    v = LibraryGridAdapter(path).load()[0]["versions"][0]
    assert v["verified"] is True
    assert v["file_path"] is not None


def test_unverified_is_not_mislabeled(library):
    core, _, _, path = library
    core.create_game("Example Game", "PS2")
    v = LibraryGridAdapter(path).load()[0]["versions"][0]
    assert v["verified"] is False
    assert v["origin"] is None
    assert v["physical_copies"] == 0


def test_uninitialized_or_missing_database_is_rejected(tmp_path):
    missing = tmp_path / "missing.sqlite3"
    with pytest.raises(FileNotFoundError):
        LibraryGridAdapter(missing).load()
    assert not missing.exists()
    raw = tmp_path / "empty.sqlite3"
    raw.touch()
    with pytest.raises(RuntimeError):
        LibraryGridAdapter(raw).load()


def test_newer_schema_is_rejected_without_modification(tmp_path):
    path = tmp_path / "future.sqlite3"
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version = 999")
    before = path.read_bytes()
    with pytest.raises(RuntimeError):
        LibraryGridAdapter(path).load()
    assert path.read_bytes() == before


def test_core_database_without_optional_modules_is_supported(tmp_path):
    path = tmp_path / "library.sqlite3"
    core = LibraryDatabase(path)
    core.initialize()
    core.create_game("Example Game", "PSP")
    v = LibraryGridAdapter(path).load()[0]["versions"][0]
    assert v["verified"] is False
    assert v["physical_copies"] == 0


def test_broken_optional_table_fails_closed(library):
    core, _, _, path = library
    core.create_game("Example Game", "PS2")
    with sqlite3.connect(path) as db:
        db.execute("DROP TABLE physical_copies")
        db.execute("CREATE TABLE physical_copies (quantity INTEGER)")
    with pytest.raises(RuntimeError, match="Incompatible"):
        LibraryGridAdapter(path).load()


def test_repeat_reads_are_independent_and_do_not_modify_db(library):
    core, _, _, path = library
    core.create_game("Example Game", "PS2")
    adapter = LibraryGridAdapter(path)
    before = path.read_bytes()
    first = adapter.load()
    first[0]["title"] = "Changed only in memory"
    first[0]["versions"].clear()
    second = adapter.load()
    assert second[0]["title"] == "Example Game"
    assert len(second[0]["versions"]) == 1
    assert path.read_bytes() == before


def test_qt_grid_contract_with_real_adapter_data(library):
    from PySide6.QtWidgets import QApplication
    from game_archive_manager.library.grid_view import MasterLibraryGrid

    core, _, digital, path = library
    gid = core.create_game("Example Adventure", "PS2")
    version_id = _first_version(core, gid)
    digital.mark_imported_verified(version_id)
    app = QApplication.instance() or QApplication([])
    grid = MasterLibraryGrid()
    try:
        grid.set_library(LibraryGridAdapter(path).load())
        assert grid.tree.topLevelItemCount() == 1
        row = grid.tree.topLevelItem(0)
        assert row.text(0) == "Example Adventure"
        assert row.text(1) == "PS2"
        assert row.text(2) == "1/1 verified"
        assert row.child(0).text(2) == "Verified"
        assert "spreadsheet" in row.child(0).toolTip(2)
    finally:
        grid.close()
