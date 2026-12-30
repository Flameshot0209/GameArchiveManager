"""Main-window import integration tests; all writable paths are pytest tmp_path."""
from __future__ import annotations

import csv

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox, QPushButton

from game_archive_manager.app import MainWindow
from game_archive_manager.library.connected_view import ConnectedLibraryPanel
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.main_import_dialog import DevelopmentLibraryImportDialog
from game_archive_manager.library.physical import PhysicalCollection


@pytest.fixture
def qtapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def development(qtapp, tmp_path):
    path = tmp_path / "data" / "development_library.sqlite3"
    path.parent.mkdir(parents=True)
    LibraryDatabase(path).initialize()
    DigitalArchive(path).initialize()
    PhysicalCollection(path).initialize()
    pane = ConnectedLibraryPanel(development_path=path)
    yield pane, path, tmp_path
    if pane._import_dialog is not None:
        pane._import_dialog.reject()
    pane.close()


def make_csv(path):
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(("Game Title", "Preferred Platform", "Downloaded / Archived"))
        writer.writerows((
            ("Integration - Puzzle", "DS", "No"),
            ("Integration - Racer", "PSP", "Yes"),
        ))


def select_source_row(review, source_row):
    for n, proposal in enumerate(review.session.plan.rows):
        if proposal.source_row == source_row:
            idx = review.filter.mapFromSource(review.model.index(n, 0))
            assert idx.isValid()
            review.table.setCurrentIndex(idx)
            review.table.selectRow(idx.row())
            return
    raise AssertionError("Missing row")


def test_no_db_created_on_main_library_startup(qtapp, tmp_path):
    path = tmp_path / "uninitialized" / "development_library.sqlite3"
    panel = ConnectedLibraryPanel(development_path=path)
    try:
        assert not panel.import_button.isEnabled()
        assert not panel.open_spreadsheet_import()
        assert not path.exists()
        assert not path.parent.exists()
        assert panel._import_dialog is None
    finally:
        panel.close()


def test_development_library_enables_import_button(development):
    panel, path, root = development
    assert panel.library_path == path
    assert panel.import_button.isEnabled()
    assert panel.refresh_button.isEnabled()
    assert len(LibraryDatabase(path).list_games()) == 0
    assert not (root / "data" / "import_backups").exists()


def test_external_sqlite_is_strictly_read_only(development):
    panel, path, root = development
    external = root / "other.sqlite3"
    LibraryDatabase(external).initialize()
    assert panel.open_database(external)
    assert not panel.import_button.isEnabled()
    assert not panel.open_spreadsheet_import()
    assert panel._import_dialog is None
    assert len(LibraryDatabase(external).list_games()) == 0
    assert not (root / "data" / "import_backups").exists()
    assert panel.open_database(path)
    assert panel.import_button.isEnabled()


def test_external_database_selection_by_button_never_auto_imports(development):
    panel, path, root = development
    external = root / "other.sqlite3"
    LibraryDatabase(external).initialize()
    assert panel.open_database(external)
    assert not panel.import_button.isEnabled()
    assert not panel.open_spreadsheet_import()
    assert panel.library_path == external
    assert len(LibraryDatabase(external).list_games()) == 0


def test_unreadable_external_file_does_not_unlock_import(development):
    panel, path, root = development
    external = root / "other.sqlite3"
    LibraryDatabase(external).initialize()
    assert panel.open_database(external)
    bad = root / "not_sqlite.sqlite3"
    bad.write_text("not sqlite", encoding="utf-8")
    assert not panel.open_database(bad)
    assert panel.library_path == external
    assert not panel.import_button.isEnabled()


def test_open_dialog_without_spreadsheet_is_read_only(development):
    panel, path, root = development
    assert panel.open_spreadsheet_import()
    dialog = panel._import_dialog
    assert isinstance(dialog, DevelopmentLibraryImportDialog)
    assert dialog.review.draft is None
    assert not dialog.review.execute_button.isEnabled()
    assert not panel.import_button.isEnabled()
    assert not panel.open_button.isEnabled()
    assert not (root / "data" / "import_backups").exists()
    assert len(LibraryDatabase(path).list_games()) == 0
    dialog.reject()
    assert panel._import_dialog is None
    assert panel.import_button.isEnabled()
    assert panel.open_button.isEnabled()


def test_import_dialog_native_buttons_and_shared_footer(development):
    panel, path, root = development
    assert panel.open_spreadsheet_import()
    dialog = panel._import_dialog
    assert dialog.windowFlags() & Qt.WindowType.WindowMinimizeButtonHint
    assert dialog.windowFlags() & Qt.WindowType.WindowMaximizeButtonHint
    assert dialog.review.execute_button.parent() is dialog
    assert dialog.review.execution_status.parent() is dialog
    assert dialog.review.layout().itemAt(dialog.review.layout().count() - 1).widget() is dialog.review.summary_label
    assert dialog.review.draft is None
    assert not dialog.review.execute_button.isEnabled()
    dialog.reject()


def test_same_button_reuses_existing_dialog(development):
    panel, _, _ = development
    assert panel.open_spreadsheet_import()
    first = panel._import_dialog
    assert panel.open_spreadsheet_import()
    assert panel._import_dialog is first
    first.reject()


def test_source_review_does_not_change_data_or_create_backup(development):
    panel, path, root = development
    source = root / "test_list.csv"
    make_csv(source)
    assert panel.open_spreadsheet_import()
    panel._import_dialog.review.load_file(source)
    review = panel._import_dialog.review
    assert review.auto_review_ui.proxy.report is not None
    assert review.draft.summary().create == 2
    assert review.draft.summary().unresolved == 0
    assert len(LibraryDatabase(path).list_games()) == 0
    assert panel.grid.tree.topLevelItemCount() == 0
    assert not (root / "data" / "import_backups").exists()


def test_cancelled_confirmation_does_not_import(development, monkeypatch):
    panel, path, root = development
    source = root / "test_list.csv"
    make_csv(source)
    assert panel.open_spreadsheet_import()
    review = panel._import_dialog.review
    review.load_file(source)
    assert review.draft.summary().create == 2  # Automatic in-memory approvals.
    monkeypatch.setattr(QDialog, "exec", lambda self: QDialog.DialogCode.Rejected)
    assert not review.execute_import()
    assert len(LibraryDatabase(path).list_games()) == 0
    assert panel.grid.tree.topLevelItemCount() == 0
    assert not (root / "data" / "import_backups").exists()


def test_main_window_import_confirmation_refreshes_grid(development, monkeypatch):
    panel, path, root = development
    source = root / "test_list.csv"
    make_csv(source)
    assert panel.open_spreadsheet_import()
    review = panel._import_dialog.review
    review.load_file(source)
    assert review.draft.summary().create == 2  # No separate approval clicks.
    assert review.execute_button.isEnabled()
    monkeypatch.setattr(QDialog, "exec", lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(QMessageBox, "information", lambda *args, **kwargs: QMessageBox.StandardButton.Ok)
    assert review.execute_import()
    assert panel.grid.tree.topLevelItemCount() == 2  # automatic callback refresh
    assert sorted(g["title"] for g in LibraryDatabase(path).list_games()) == [
        "Integration - Puzzle", "Integration - Racer",
    ]
    assert len(list((root / "data" / "import_backups").iterdir())) == 1
    assert review.execute_button.isEnabled()
    assert not review.execute_import()  # Completed draft is a harmless no-op.
    review.load_file(source)
    assert review.draft.summary().ready
    assert "previously imported" in review.summary_label.text()
    assert review.execute_import()
    assert panel.grid.tree.topLevelItemCount() == 2
    assert len(LibraryDatabase(path).list_games()) == 2
    assert len(list((root / "data" / "import_backups").iterdir())) == 1
    assert panel._import_dialog is not None
    panel._import_dialog.reject()
    assert panel.import_button.isEnabled()


def test_main_import_hides_redundant_review_buttons(development):
    panel, path, root = development
    source = root / "auto-review.csv"
    make_csv(source)
    assert panel.open_spreadsheet_import()
    review = panel._import_dialog.review
    assert review.auto_review_on_load
    assert review.auto_review_ui.scan_button.isHidden()
    assert review.auto_review_ui.bulk_button.isHidden()
    review.load_file(source)
    assert review.auto_review_ui.proxy.report is not None
    assert review.draft.summary().create == 2
    assert review.draft.summary().ready
    assert review.execute_button.isEnabled()
    assert len(LibraryDatabase(path).list_games()) == 0
    assert not (root / "data" / "import_backups").exists()


def test_auto_approvals_can_be_manually_overridden_or_reset_by_reload(development):
    panel, path, root = development
    first = root / "first.csv"
    second = root / "second.csv"
    make_csv(first)
    second.write_text(
        "Game Title,Preferred Platform,Downloaded / Archived\n"
        "Different Title,PS2,No\n", encoding="utf-8")
    assert panel.open_spreadsheet_import()
    review = panel._import_dialog.review
    review.load_file(first)
    assert review.draft.summary().create == 2
    select_source_row(review, 2)
    assert review.skip_selected()
    assert review.draft.summary().skipped == 1
    assert review.draft.summary().create == 1
    # Reanalyzing the same draft must not erase a deliberate skip.
    assert review.auto_review_ui.scan() is not None
    assert review.draft.decision_for(2).action == "skip"
    review.load_file(second)
    assert review.draft.summary().total == 1
    assert review.draft.summary().create == 1
    assert review.draft.summary().skipped == 0
    assert review.auto_review_ui.proxy.report is not None
    assert len(LibraryDatabase(path).list_games()) == 0
    assert not (root / "data" / "import_backups").exists()


def test_main_application_includes_spreadsheet_import_button(qtapp):
    window = MainWindow()
    try:
        button = window.findChild(QPushButton, "importSpreadsheetIntoDevelopment")
        assert button is not None
    finally:
        window.close()
