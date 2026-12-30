"""Stage 3B: display-title edits remain draft-only until confirmed import."""
from __future__ import annotations

import csv
import json
import os
import sqlite3

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.main_import_dialog import DevelopmentLibraryImportDialog
from game_archive_manager.library.import_execution import ImportExecutionDraft
from game_archive_manager.library.transactional_import import (
    ImportDecision, execute_approved_import)


@pytest.fixture
def host(tmp_path):
    app = QApplication.instance() or QApplication([])
    db = tmp_path / "development_library.sqlite3"
    LibraryDatabase(db).initialize()
    DigitalArchive(db).initialize()
    PhysicalCollection(db).initialize()
    dialog = DevelopmentLibraryImportDialog(db, tmp_path / "backups")
    yield dialog, db, tmp_path
    dialog.close()


def make_source(path, rows):
    with path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(("Game Title", "Preferred Platform", "Downloaded / Archived"))
        writer.writerows(rows)


def select(review, source_row):
    ix = next(i for i, r in enumerate(review.session.plan.rows)
              if r.source_row == source_row)
    idx = review.filter.mapFromSource(review.model.index(ix, 0))
    assert idx.isValid()
    review.table.setCurrentIndex(idx)
    review.table.selectRow(idx.row())


def answers(monkeypatch, answer):
    monkeypatch.setattr(QMessageBox, "question", lambda *args, **kwargs: answer)
    monkeypatch.setattr(
        QDialog, "exec", lambda self: (QDialog.DialogCode.Accepted
                                      if answer == QMessageBox.StandardButton.Yes
                                      else QDialog.DialogCode.Rejected))
    monkeypatch.setattr(QMessageBox, "information", lambda *args, **kwargs: QMessageBox.StandardButton.Ok)


def test_confirm_rename_is_pending_and_cancelled_import_is_read_only(host, monkeypatch):
    dialog, db, folder = host
    source = folder / "rename.csv"
    make_source(source, [("Persona 5 Royal (PS5)", "PS5", "No")])
    original = source.read_bytes()
    review = dialog.review
    review.load_file(source)
    assert review.draft.summary().create == 1
    select(review, 2)
    assert not review.title_bar.isHidden()
    assert review.title_entry.text() == "Persona 5 Royal"
    answers(monkeypatch, QMessageBox.StandardButton.Yes)
    assert review.confirm_import_title()
    assert review.draft.display_title_changes() == {2: "Persona 5 Royal"}
    assert review.model.data(review.model.index(0, 1)) == "Persona 5 Royal"
    assert review.draft.plan.rows[0].title_or_package == "Persona 5 Royal (PS5)"
    assert not LibraryDatabase(db).list_games()
    assert not (folder / "backups").exists()
    answers(monkeypatch, QMessageBox.StandardButton.No)
    assert not review.execute_import()
    assert not LibraryDatabase(db).list_games()
    assert source.read_bytes() == original


def test_confirmed_import_stores_new_display_title_and_original_provenance(host, monkeypatch):
    dialog, db, folder = host
    source = folder / "save.csv"
    make_source(source, [("Persona 5 Royal (PS5)", "PS5", "Yes")])
    review = dialog.review
    review.load_file(source)
    select(review, 2)
    answers(monkeypatch, QMessageBox.StandardButton.Yes)
    assert review.confirm_import_title()
    assert review.execute_import()
    games = LibraryDatabase(db).list_games()
    assert len(games) == 1 and games[0]["title"] == "Persona 5 Royal"
    with sqlite3.connect(db) as conn:
        title, raw = conn.execute(
            "SELECT title_snapshot,raw_cells_json FROM spreadsheet_import_rows"
        ).fetchone()
    assert title == "Persona 5 Royal (PS5)"
    assert json.loads(raw)[0] == "Persona 5 Royal (PS5)"
    assert len(list((folder / "backups").glob("*"))) == 1
    assert source.read_bytes().startswith(b"Game Title,")


def test_keep_original_and_review_later_never_write(host):
    dialog, db, folder = host
    source = folder / "source.csv"
    make_source(source, [("Persona 5 Royal (PS5)", "PS5", "No")])
    review = dialog.review
    review.load_file(source)
    select(review, 2)
    assert review.defer_import_title()
    assert review.draft.display_title_changes() == {}
    assert review.auto_review_ui.title_actions[2] == "later"
    assert review.keep_original_import_title()
    assert review.auto_review_ui.title_actions[2] == "kept"
    assert review.draft.display_title_changes() == {}
    assert not LibraryDatabase(db).list_games()
    assert not (folder / "backups").exists()


def test_custom_title_cannot_collide_with_another_source_row(host, monkeypatch):
    dialog, db, folder = host
    source = folder / "collision.csv"
    make_source(source, [("AAA001", "PS5", "No"), ("BBB002", "PS5", "No")])
    review = dialog.review
    review.load_file(source)
    with pytest.raises(ValueError, match="source row"):
        review.draft.set_display_title(2, "BBB002")
    assert review.draft.display_title_changes() == {}
    # Even a caller that bypasses the review-layer guard is blocked by the
    # transactional writer on the same console.
    original = review.draft.decisions()
    forged = (ImportDecision(original[0].source_row, "create_game", display_title="BBB002"),
              original[1])
    with pytest.raises(ValueError):
        execute_approved_import(review.draft.plan, forged,
                                database_path=db, backup_directory=folder / "backups")
    assert not LibraryDatabase(db).list_games()
    assert not (folder / "backups").exists()


def test_grouped_cross_console_row_requires_shared_title(host, monkeypatch):
    dialog, db, folder = host
    source = folder / "group.csv"
    make_source(source, [("Example Game (PS5)", "PS5", "No"),
                         ("Example Game (PS4)", "PS4", "No")])
    review = dialog.review
    review.load_file(source)
    select(review, 2)
    assert review.auto_review_ui.cross_console_groups
    review.title_entry.setText("Completely Different Game")
    monkeypatch.setattr(QMessageBox, "warning",
                        lambda *args, **kwargs: QMessageBox.StandardButton.Ok)
    assert not review.confirm_import_title()
    assert not review.draft.display_title_changes()
    review.title_entry.setText("Example Game")
    answers(monkeypatch, QMessageBox.StandardButton.Yes)
    assert review.confirm_import_title()
    assert review.draft.display_title_changes()[2] == "Example Game"
    assert not LibraryDatabase(db).list_games()


def test_second_spreadsheet_resets_title_state(host, monkeypatch):
    dialog, db, folder = host
    first, second = folder / "first.csv", folder / "second.csv"
    make_source(first, [("Persona 5 Royal (PS5)", "PS5", "No")])
    make_source(second, [("Mario Kart DS", "DS", "No")])
    review = dialog.review
    review.load_file(first)
    select(review, 2)
    answers(monkeypatch, QMessageBox.StandardButton.Yes)
    assert review.confirm_import_title()
    review.load_file(second)
    assert review.draft.display_title_changes() == {}
    assert not review.auto_review_ui.title_actions
    assert review.model.data(review.model.index(0, 1)) == "Mario Kart DS"
    assert not LibraryDatabase(db).list_games()
