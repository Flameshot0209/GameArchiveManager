"""Regression tests for the explicit SQLite -> GUI -> main-window integration."""

from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from game_archive_manager.app import MainWindow
from game_archive_manager.library.connected_view import ConnectedLibraryPanel
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.view import LibraryView


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def test_launch_does_not_create_database(qapp, tmp_path):
    path = tmp_path / "missing" / "master.sqlite3"
    panel = ConnectedLibraryPanel(development_path=path)
    try:
        assert panel.library_path is None
        assert panel.grid.tree.topLevelItemCount() == 0
        assert not path.exists()
        assert not path.parent.exists()
    finally:
        panel.close()


def test_create_development_database_only_on_explicit_action(qapp, tmp_path):
    path = tmp_path / "data" / "master.sqlite3"
    panel = ConnectedLibraryPanel(development_path=path)
    try:
        assert not path.exists()
        assert panel.create_development_library() is True
        assert path.is_file()
        assert panel.grid.tree.topLevelItemCount() == 0
        assert panel.library_path == path
        assert panel.refresh_button.isEnabled()
    finally:
        panel.close()


def test_button_click_triggers_empty_database_creation(qapp, tmp_path):
    path = tmp_path / "master.sqlite3"
    panel = ConnectedLibraryPanel(development_path=path)
    try:
        panel.create_button.click()
        assert path.is_file()
        assert panel.library_path == path
        assert not panel.create_button.isEnabled()
    finally:
        panel.close()


def test_load_existing_library_with_nested_versions(qapp, tmp_path):
    path = tmp_path / "lib.sqlite3"
    db = LibraryDatabase(path)
    db.initialize()
    PhysicalCollection(path).initialize()
    DigitalArchive(path).initialize()
    gid = db.create_game("Sample Adventure", "PS2")
    db.add_version(gid, "GameCube")
    panel = ConnectedLibraryPanel(development_path=tmp_path / "other.sqlite3")
    try:
        assert panel.open_database(path) is True
        assert panel.grid.tree.topLevelItemCount() == 1
        row = panel.grid.tree.topLevelItem(0)
        assert row.text(0) == "Sample Adventure"
        assert row.text(1) == "PS2"
        assert row.childCount() == 2
        assert panel.grid.footer.text() == "1 games  |  2 console versions"
    finally:
        panel.close()


def test_new_external_file_is_never_initialized(qapp, tmp_path):
    path = tmp_path / "nonexistent.sqlite3"
    panel = ConnectedLibraryPanel(development_path=tmp_path / "dev.sqlite3")
    try:
        assert panel.open_database(path) is False
        assert not path.exists()
    finally:
        panel.close()


def test_bad_external_database_does_not_replace_working_rows(qapp, tmp_path):
    good = tmp_path / "good.sqlite3"
    db = LibraryDatabase(good)
    db.initialize()
    db.create_game("Existing Game", "PSP")
    bad = tmp_path / "bad.sqlite3"
    bad.write_text("not sqlite")
    before = bad.read_bytes()
    panel = ConnectedLibraryPanel(development_path=tmp_path / "unused.sqlite3")
    try:
        assert panel.open_database(good) is True
        assert panel.open_database(bad) is False
        assert panel.grid.tree.topLevelItemCount() == 1
        assert panel.library_path == good
        assert bad.read_bytes() == before
    finally:
        panel.close()


def test_refresh_shows_new_games_without_changing_database(qapp, tmp_path):
    path = tmp_path / "lib.sqlite3"
    db = LibraryDatabase(path)
    db.initialize()
    panel = ConnectedLibraryPanel(development_path=tmp_path / "other.sqlite3")
    try:
        assert panel.open_database(path) is True
        assert panel.grid.tree.topLevelItemCount() == 0
        db.create_game("New Game", "DS")
        assert panel.refresh() is True
        assert panel.grid.tree.topLevelItemCount() == 1
        assert panel.grid.tree.topLevelItem(0).text(0) == "New Game"
    finally:
        panel.close()


def test_restart_opens_existing_development_library_read_only(qapp, tmp_path):
    path = tmp_path / "dev.sqlite3"
    db = LibraryDatabase(path)
    db.initialize()
    db.create_game("Example Puzzle", "GBA")
    panel = ConnectedLibraryPanel(development_path=path)
    try:
        assert panel.library_path == path
        assert panel.grid.tree.topLevelItemCount() == 1
        assert panel.grid.tree.topLevelItem(0).text(0) == "Example Puzzle"
    finally:
        panel.close()


def test_main_window_has_real_grid_and_preserves_libraryview(qapp):
    window = MainWindow()
    try:
        legacy_slot = window.findChild(LibraryView)
        assert legacy_slot is not None
        assert legacy_slot.connected_panel is not None
        assert legacy_slot.connected_panel.grid.objectName() == "masterLibraryGrid"
        assert window.windowTitle() == "Game Archive Manager"
    finally:
        window.close()


def test_statuses_and_copies_are_drawn_via_unmodified_grid(qapp, tmp_path):
    path = tmp_path / "lib.sqlite3"
    core = LibraryDatabase(path)
    core.initialize()
    physical = PhysicalCollection(path)
    physical.initialize()
    digital = DigitalArchive(path)
    digital.initialize()
    gid = core.create_game("Sample Adventure", "PS2")
    ps2_id = core.list_versions(gid)[0]["id"]
    physical.set_copies(ps2_id, "Me", 2)
    digital.mark_imported_verified(ps2_id)
    panel = ConnectedLibraryPanel(development_path=tmp_path / "unused.sqlite3")
    try:
        assert panel.open_database(path) is True
        row = panel.grid.tree.topLevelItem(0)
        child = row.child(0)
        assert row.text(2) == "1/1 verified"
        assert child.text(2) == "Verified"
        assert child.text(3) == "2"
        assert "spreadsheet" in child.toolTip(2)
    finally:
        panel.close()


def test_no_fake_game_records_on_creation(qapp, tmp_path):
    path = tmp_path / "new.sqlite3"
    panel = ConnectedLibraryPanel(development_path=path)
    try:
        assert panel.create_development_library() is True
        assert LibraryDatabase(path).list_games() == []
    finally:
        panel.close()
