"""Master Library details and verification history, using synthetic records only."""
from contextlib import closing
import sqlite3

import pytest
from PySide6.QtCore import Qt, QCoreApplication, QEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPlainTextEdit, QTabWidget

from game_archive_manager.library.connected_view import ConnectedLibraryPanel
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.library_preservation_details import read_library_preservation_details



# Retain the application across the suite, including deferred Qt destruction.
# Recreating QApplication between widget modules can abort native Qt on Windows.
@pytest.fixture(scope="session")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def library(tmp_path):
    path = tmp_path / "library.sqlite3"
    lib = LibraryDatabase(path)
    lib.initialize()
    gid = lib.create_game("Synthetic Adventure", "DS")
    ds = lib.list_versions(gid)[0]["id"]
    wii = lib.add_version(gid, "Wii", "Special Edition")
    other = lib.create_game("Other Game", "PS2")
    other_vid = lib.list_versions(other)[0]["id"]
    copies = PhysicalCollection(path)
    copies.initialize()
    copies.set_copies(ds, "Owner A", 2)
    copies.set_copies(ds, "Owner B", 1)
    digital = DigitalArchive(path)
    digital.initialize()
    digital.mark_imported_verified(ds)
    digital.mark_imported_verified(wii)
    fixture = tmp_path / "synthetic.bin"
    fixture.write_bytes(b"synthetic fixture for testing only")
    digital.verify_file(wii, fixture)
    fixture.unlink()
    digital.mark_imported_verified(other_vid)
    return path, gid, ds, wii, other


def test_recorded_ownership_and_verification_do_not_probe_missing_archive(library):
    path, gid, ds, wii, other = library
    before = path.read_bytes()
    details = read_library_preservation_details(path, gid, wii)
    assert details.selected_version_id == wii
    assert details.overview.index(wii) < details.overview.index("[version ID: " + ds)
    assert "Recorded physical copies: 3" in details.overview
    assert "Owner A: 2" in details.overview and "Owner B: 1" in details.overview
    assert "Imported Verified" in details.overview
    assert "Application Verified" in details.overview
    assert "current availability unknown" in details.overview
    assert "synthetic.bin" in details.overview
    assert "No independent hash comparison recorded" in details.overview
    assert details.history.count("Imported Verified") == 2
    assert details.history.count("Application Verified") == 1
    assert other not in details.overview and "Other Game" not in details.history
    assert path.read_bytes() == before


def test_absent_modules_distinguished_from_empty_records(tmp_path):
    path = tmp_path / "library.sqlite3"
    lib = LibraryDatabase(path)
    lib.initialize()
    gid = lib.create_game("Bare Game", "DS")
    raw = path.read_bytes()
    report = read_library_preservation_details(path, gid)
    assert "Physical ownership records unavailable" in report.overview
    assert "Digital verification records unavailable" in report.overview
    assert "Digital event history unavailable" in report.history
    assert path.read_bytes() == raw
    PhysicalCollection(path).initialize()
    DigitalArchive(path).initialize()
    raw = path.read_bytes()
    report = read_library_preservation_details(path, gid)
    assert "Recorded physical copies: 0" in report.overview
    assert "No digital verification record" in report.overview
    assert "No verification events recorded" in report.history
    assert path.read_bytes() == raw


def test_stale_ids_and_missing_file_refuse_without_writes(library, tmp_path):
    path, gid, ds, wii, other = library
    raw = path.read_bytes()
    with pytest.raises(ValueError, match="no longer exists"):
        read_library_preservation_details(path, "missing")
    with pytest.raises(ValueError, match="no longer belongs"):
        read_library_preservation_details(path, other, ds)
    missing = tmp_path / "missing.sqlite3"
    with pytest.raises(FileNotFoundError):
        read_library_preservation_details(missing, gid)
    assert not missing.exists()
    assert path.read_bytes() == raw


def test_incompatible_optional_schema_refuses(library):
    path, gid, *_ = library
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE digital_events")
        db.execute("CREATE TABLE digital_events (unknown TEXT)")
    raw = path.read_bytes()
    with pytest.raises(RuntimeError, match="Incompatible Master Library table"):
        read_library_preservation_details(path, gid)
    assert path.read_bytes() == raw


def select_game(panel, gid):
    for i in range(panel.grid.tree.topLevelItemCount()):
        item = panel.grid.tree.topLevelItem(i)
        if item.data(0, Qt.ItemDataRole.UserRole) == gid:
            panel.grid.tree.setCurrentItem(item)
            return item
    raise AssertionError("Missing game")


def text(dialog, name):
    display = dialog.findChild(QPlainTextEdit, name)
    assert display.isReadOnly()
    return display.toPlainText()


def test_native_list_and_tile_details(qapp, library, tmp_path):
    path, gid, ds, wii, other = library
    raw = path.read_bytes()
    panel = ConnectedLibraryPanel(development_path=tmp_path / "unused.sqlite3")
    try:
        assert not panel.details_button.isEnabled()
        assert panel.open_database(path)
        panel.show()
        qapp.processEvents()
        parent = select_game(panel, gid)
        assert panel.details_button.isEnabled()
        QTest.mouseClick(panel.details_button, Qt.MouseButton.LeftButton)
        dialog = panel._details_dialog
        assert dialog.isVisible()
        assert "Selected version: All versions" in text(dialog, "libraryPreservationOverview")
        assert "Application Verified" in text(dialog, "libraryPreservationHistory")
        tabs = dialog.findChild(QTabWidget, "libraryPreservationTabs")
        assert tabs.count() == 2
        dialog.close()
        assert not panel._details_dialog.isVisible()
        assert text(panel._details_dialog, "libraryPreservationOverview") == ""
        assert text(panel._details_dialog, "libraryPreservationHistory") == ""
        parent.setExpanded(True)
        child = next(parent.child(i) for i in range(parent.childCount())
                     if parent.child(i).data(0, Qt.ItemDataRole.UserRole) == wii)
        panel.grid.tree.setCurrentItem(child)
        assert panel.open_preservation_details()
        assert f"Selected version: {wii}" in text(panel._details_dialog, "libraryPreservationOverview")
        panel._details_dialog.close()
        panel.grid.view_selector.setCurrentIndex(1)
        tile = next(panel.grid.tiles.item(i) for i in range(panel.grid.tiles.count())
                    if panel.grid.tiles.item(i).data(Qt.ItemDataRole.UserRole) == gid)
        panel.grid.tiles.setCurrentItem(tile)
        assert panel.grid.tiles.preview_version(tile, wii)
        QTest.mouseClick(panel.details_button, Qt.MouseButton.LeftButton)
        assert f"Selected version: {wii}" in text(panel._details_dialog, "libraryPreservationOverview")
        assert "Saved preferred: No" in text(panel._details_dialog, "libraryPreservationOverview")
        assert panel.refresh()
        assert not panel._details_dialog.isVisible()
        assert text(panel._details_dialog, "libraryPreservationOverview") == ""
        assert text(panel._details_dialog, "libraryPreservationHistory") == ""
        assert path.read_bytes() == raw
    finally:
        panel.close()
        panel.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


def test_hidden_selection_cannot_open_details(qapp, library, tmp_path):
    path, gid, ds, wii, other = library
    panel = ConnectedLibraryPanel(development_path=tmp_path / "unused.sqlite3")
    try:
        assert panel.open_database(path)
        select_game(panel, gid)
        panel.grid.search.setText("not present anywhere")
        assert not panel.details_button.isEnabled()
        assert not panel.open_preservation_details()
        panel.grid.search.clear()
        panel.grid.view_selector.setCurrentIndex(1)
        tile = panel.grid.tiles.item(0)
        panel.grid.tiles.setCurrentItem(tile)
        panel.grid.search.setText("not present anywhere")
        assert not panel.details_button.isEnabled()
        assert not panel.open_preservation_details()
    finally:
        panel.close()
        panel.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()


def test_library_switch_closes_previous_details(qapp, library, tmp_path):
    path, gid, *_ = library
    panel = ConnectedLibraryPanel(development_path=tmp_path / "unused.sqlite3")
    other_path = tmp_path / "second.sqlite3"
    LibraryDatabase(other_path).initialize()
    try:
        assert panel.open_database(path)
        select_game(panel, gid)
        assert panel.open_preservation_details()
        assert panel.open_database(other_path)
        assert not panel._details_dialog.isVisible()
        assert text(panel._details_dialog, "libraryPreservationOverview") == ""
        assert text(panel._details_dialog, "libraryPreservationHistory") == ""
        assert not panel.details_button.isEnabled()
        assert not panel.open_preservation_details()
    finally:
        panel.close()
        panel.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()

def test_compact_details_stays_beside_view_selector(qapp, library, tmp_path):
    path, gid, *_ = library
    panel = ConnectedLibraryPanel(development_path=tmp_path / "unused.sqlite3",
                                  compact_workspace=True)
    try:
        assert panel.open_database(path)
        panel.resize(640, 450)
        panel.show()
        qapp.processEvents()
        button, grid = panel.details_button, panel.grid
        grid.tree.clearSelection()
        qapp.processEvents()
        assert button.isVisible() and not button.isEnabled()
        assert grid.view_controls.indexOf(button) == grid.view_controls.indexOf(grid.view_selector) + 1
        before = grid.views.geometry()
        select_game(panel, gid)
        qapp.processEvents()
        assert button.isVisible() and button.isEnabled()
        assert grid.views.geometry() == before
        grid.tree.clearSelection()
        qapp.processEvents()
        assert button.isVisible() and not button.isEnabled()
        assert grid.views.geometry() == before
        grid.view_selector.setCurrentIndex(1)
        grid.tiles.setCurrentItem(grid.tiles.item(0))
        qapp.processEvents()
        assert button.isVisible() and button.isEnabled()
        grid.tiles.clearSelection()
        assert button.isVisible() and not button.isEnabled()
    finally:
        panel.close()
        panel.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        qapp.processEvents()
