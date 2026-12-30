"""Windows Qt integration tests; every writer targets tmp_path only."""
from pathlib import Path
import csv

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.grid_adapter import LibraryGridAdapter
from game_archive_manager.library.import_workflow_view import (
    ExecutableImportReviewPanel, LABELS,
)
from game_archive_manager.library.import_workflow_demo import prepare_demo_environment


@pytest.fixture
def qtapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def laboratory(tmp_path, qtapp, monkeypatch):
    path, source = prepare_demo_environment(tmp_path)
    panel = ExecutableImportReviewPanel(path, tmp_path / "backups")
    panel.load_file(source)
    yield panel, path, source, tmp_path
    panel.close()


def _select(panel, row):
    for position, entry in enumerate(panel.session.plan.rows):
        if entry.source_row == row:
            proxy_index = panel.filter.mapFromSource(panel.model.index(position, 0))
            assert proxy_index.isValid()
            panel.table.setCurrentIndex(proxy_index)
            panel.table.selectRow(proxy_index.row())
            return
    raise AssertionError(f"Source row {row} not in plan")


def _answer(monkeypatch, choice):
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: choice)
    monkeypatch.setattr(
        QDialog, "exec", lambda self: (QDialog.DialogCode.Accepted
                                      if choice == QMessageBox.StandardButton.Yes
                                      else QDialog.DialogCode.Rejected))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: QMessageBox.StandardButton.Ok)


def test_preview_does_not_write_or_create_backup(laboratory):
    panel, path, _, root = laboratory
    assert len(LibraryDatabase(path).list_games()) == 1
    assert not (root / "backups").exists()
    assert panel.draft.summary().unresolved == 4
    assert not panel.execute_button.isEnabled()


def test_existing_game_is_not_silently_approved(laboratory, monkeypatch):
    panel, path, _, _ = laboratory
    _answer(monkeypatch, QMessageBox.StandardButton.No)
    _select(panel, 2)
    assert not panel.approve_selected()
    assert panel.draft.summary().unresolved == 4
    assert len(LibraryDatabase(path).list_games()) == 1


def test_create_new_only_with_explicit_row_choice(laboratory):
    panel, _, _, _ = laboratory
    _select(panel, 4)
    assert panel.approve_selected()
    assert panel.draft.decision_for(4).action == "create_game"
    assert panel.model.data(panel.model.index(2, 5)) == LABELS["create_game"]
    assert panel.draft.summary().unresolved == 3


def test_skip_and_reset_keep_database_unchanged(laboratory):
    panel, path, _, _ = laboratory
    _select(panel, 5)
    assert panel.skip_selected()
    assert panel.draft.decision_for(5).action == "skip"
    assert panel.reset_selected()
    assert panel.draft.decision_for(5) is None
    assert len(LibraryDatabase(path).list_games()) == 1


def test_match_existing_version_requires_selection(laboratory):
    panel, path, _, _ = laboratory
    _select(panel, 2)
    assert not panel.match_selected()  # no target auto-selected
    existing_id = LibraryDatabase(path).list_versions(
        LibraryDatabase(path).list_games()[0]["id"])[0]["id"]
    panel.version_combo.setCurrentIndex(panel.version_combo.findData(existing_id))
    assert panel.match_selected()
    assert panel.draft.decision_for(2).action == "use_version"
    assert panel.model.data(panel.model.index(0, 5)) == LABELS["use_version"]


def test_attach_new_console_version_is_separate_choice(laboratory):
    panel, path, _, _ = laboratory
    _select(panel, 3)
    gid = LibraryDatabase(path).list_games()[0]["id"]
    panel.game_combo.setCurrentIndex(panel.game_combo.findData(gid))
    assert panel.attach_selected()
    assert panel.draft.decision_for(3).action == "add_version"
    assert len(LibraryDatabase(path).list_versions(gid)) == 1


def test_unknown_multi_game_package_is_blocked(laboratory, monkeypatch):
    panel, path, _, _ = laboratory
    _answer(monkeypatch, QMessageBox.StandardButton.Yes)
    _select(panel, 5)
    assert not panel.approve_selected()
    assert not panel.separate_selected()
    assert panel.skip_selected()
    assert len(LibraryDatabase(path).list_games()) == 1


def test_cannot_import_while_rows_unresolved(laboratory, monkeypatch):
    panel, path, _, root = laboratory
    _answer(monkeypatch, QMessageBox.StandardButton.Yes)
    _select(panel, 4)
    panel.approve_selected()
    assert not panel.execute_import()
    assert not (root / "backups").exists()
    assert len(LibraryDatabase(path).list_games()) == 1


def _approve_complete(panel, path):
    gid = LibraryDatabase(path).list_games()[0]["id"]
    vid = LibraryDatabase(path).list_versions(gid)[0]["id"]
    _select(panel, 2)
    panel.version_combo.setCurrentIndex(panel.version_combo.findData(vid))
    assert panel.match_selected()
    _select(panel, 3)
    panel.game_combo.setCurrentIndex(panel.game_combo.findData(gid))
    assert panel.attach_selected()
    _select(panel, 4)
    assert panel.approve_selected()
    _select(panel, 5)
    assert panel.skip_selected()
    assert panel.draft.summary().ready
    assert panel.execute_button.isEnabled()


def test_cancel_confirmation_never_writes(laboratory, monkeypatch):
    panel, path, _, root = laboratory
    _approve_complete(panel, path)
    _answer(monkeypatch, QMessageBox.StandardButton.No)
    assert not panel.execute_import()
    assert len(LibraryDatabase(path).list_games()) == 1
    assert not (root / "backups").exists()


def test_confirmed_import_and_preimport_backup(laboratory, monkeypatch):
    panel, path, _, root = laboratory
    _approve_complete(panel, path)
    _answer(monkeypatch, QMessageBox.StandardButton.Yes)
    assert panel.execute_import()
    assert len(LibraryDatabase(path).list_games()) == 2
    original = next(g for g in LibraryDatabase(path).list_games() if g["title"] == "Example Adventure")
    assert len(LibraryDatabase(path).list_versions(original["id"])) == 2
    assert len(LibraryGridAdapter(path).load()) == 2
    assert len(list((root / "backups").glob("*"))) == 1
    assert not panel.execute_button.isEnabled()
    assert not panel.execute_import()


def test_changed_source_blocks_import_without_backup(laboratory, monkeypatch):
    panel, path, source, root = laboratory
    _approve_complete(panel, path)
    source.write_text(source.read_text(encoding="utf-8") + "Changed,PSP,Yes\n", encoding="utf-8")
    _answer(monkeypatch, QMessageBox.StandardButton.Yes)
    assert not panel.execute_import()
    assert len(LibraryDatabase(path).list_games()) == 1
    assert not (root / "backups").exists()


def test_title_mismatch_requires_separate_confirmation(laboratory, monkeypatch):
    panel, path, source, _ = laboratory
    source.write_text("Game Title,Preferred Platform,Downloaded / Archived\nAlias Game,PS2,No\n", encoding="utf-8")
    panel.load_file(source)
    _select(panel, 2)
    gid = LibraryDatabase(path).list_games()[0]["id"]
    vid = LibraryDatabase(path).list_versions(gid)[0]["id"]
    panel.version_combo.setCurrentIndex(panel.version_combo.findData(vid))
    _answer(monkeypatch, QMessageBox.StandardButton.No)
    assert not panel.match_selected()
    assert panel.draft.decision_for(2) is None
    _answer(monkeypatch, QMessageBox.StandardButton.Yes)
    assert panel.match_selected()
    assert panel.draft.decision_for(2).action == "use_version"


def test_select_new_source_discards_old_decisions(laboratory):
    panel, _, source, _ = laboratory
    _select(panel, 4)
    assert panel.approve_selected()
    panel.load_file(source)
    assert panel.draft.summary().unresolved == 4
    assert panel.session.summary().unresolved == 4


def test_filtered_selection_uses_correct_source_row(laboratory):
    panel, _, _, _ = laboratory
    panel.search.setText("Example Puzzle")
    _select(panel, 4)
    assert panel.approve_selected()
    assert panel.draft.decision_for(4).action == "create_game"
    assert panel.draft.decision_for(2) is None


def test_show_summary_does_not_import(laboratory, monkeypatch):
    panel, path, _, root = laboratory
    _answer(monkeypatch, QMessageBox.StandardButton.Ok)
    panel.show_summary()
    assert len(LibraryDatabase(path).list_games()) == 1
    assert not (root / "backups").exists()


def test_demo_environment_uses_temporary_path(tmp_path):
    db, source = prepare_demo_environment(tmp_path)
    assert db.parent == tmp_path
    assert source.parent == tmp_path
    assert db.is_file() and source.is_file()
    assert len(LibraryDatabase(db).list_games()) == 1
