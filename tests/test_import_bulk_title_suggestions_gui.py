"""Stage 4B: selected-row batch title suggestions stay draft-only and safe."""
from __future__ import annotations

import csv
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QDialog,
                               QPlainTextEdit, QMessageBox)

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.main_import_dialog import DevelopmentLibraryImportDialog


@pytest.fixture
def host(tmp_path):
    app = QApplication.instance() or QApplication([])
    database = tmp_path / "development_library.sqlite3"
    LibraryDatabase(database).initialize()
    DigitalArchive(database).initialize()
    PhysicalCollection(database).initialize()
    dialog = DevelopmentLibraryImportDialog(database, tmp_path / "backups")
    yield dialog.review, database, tmp_path
    dialog.close()


def source_file(path, titles=None):
    rows = titles or [
        ("Bulk Alpha (PS5)", "PS5", "No"),
        ("Bulk Beta (PS5)", "PS5", "No"),
        ("Bulk Gamma", "PSP", "No"),
    ]
    with path.open("w", newline="", encoding="utf-8") as target:
        writer = csv.writer(target)
        writer.writerow(("Game Title", "Preferred Platform", "Downloaded / Archived"))
        writer.writerows(rows)
    return path


def select_source_rows(review, numbers):
    selection = review.table.selectionModel()
    selection.clearSelection()
    for number in numbers:
        row_index = next(i for i, row in enumerate(review.session.plan.rows)
                         if row.source_row == number)
        index = review.filter.mapFromSource(review.model.index(row_index, 0))
        assert index.isValid(), number
        selection.select(index, QItemSelectionModel.SelectionFlag.Select |
                         QItemSelectionModel.SelectionFlag.Rows)
    assert set(review._selected_source_rows()) == set(numbers)


def test_extended_selection_and_multiple_row_controls(host):
    review, db, root = host
    review.load_file(source_file(root / "source.csv"))
    assert (review.table.selectionMode() ==
            QAbstractItemView.SelectionMode.ExtendedSelection)
    select_source_rows(review, (2, 3))
    assert not review.batch_title_bar.isHidden()
    assert review.batch_title_button.isEnabled()
    assert "2 suggested titles eligible" in review.batch_title_label.text()
    assert review.title_bar.isHidden()
    assert review._selected_row_number() is None
    assert not review.approve_button.isEnabled()
    assert not review.skip_button.isEnabled()
    assert not review.match_button.isEnabled()
    assert "2 spreadsheet rows selected" in review.details.toPlainText()
    assert not LibraryDatabase(db).list_games()
    assert not (root / "backups").exists()


def test_batch_cancel_changes_nothing(host, monkeypatch):
    review, db, root = host
    source = source_file(root / "source.csv")
    original = source.read_bytes()
    review.load_file(source)
    select_source_rows(review, (2, 3))
    captured = []
    monkeypatch.setattr(review, "_confirm_bulk_title_preview",
                        lambda p, excluded: captured.append((dict(p), dict(excluded))) or False)
    assert not review.accept_selected_suggested_titles()
    assert captured == [({2: "Bulk Alpha", 3: "Bulk Beta"}, {})]
    assert review.draft.display_title_changes() == {}
    assert not LibraryDatabase(db).list_games()
    assert source.read_bytes() == original
    assert not (root / "backups").exists()


def test_bulk_acceptance_stages_only_selected_eligible_titles(host, monkeypatch):
    review, db, root = host
    source = source_file(root / "source.csv")
    original = source.read_bytes()
    review.load_file(source)
    select_source_rows(review, (2, 3, 4))
    monkeypatch.setattr(review, "_confirm_bulk_title_preview", lambda *_: True)
    assert review.accept_selected_suggested_titles()
    assert review.draft.display_title_changes() == {2: "Bulk Alpha", 3: "Bulk Beta"}
    assert review.draft.plan.rows[0].title_or_package == "Bulk Alpha (PS5)"
    assert review.draft.plan.rows[1].title_or_package == "Bulk Beta (PS5)"
    assert review.model.data(review.model.index(0, 1)) == "Bulk Alpha"
    assert review.model.data(review.model.index(1, 1)) == "Bulk Beta"
    assert review.model.data(review.model.index(2, 1)) == "Bulk Gamma"
    assert review.auto_review_ui.title_actions[2] == "renamed"
    assert review.auto_review_ui.title_actions[3] == "renamed"
    assert not LibraryDatabase(db).list_games()
    assert not (root / "backups").exists()
    assert source.read_bytes() == original


def test_bulk_respects_explicit_keep_and_review_later(host, monkeypatch):
    review, db, root = host
    review.load_file(source_file(root / "source.csv"))
    select_source_rows(review, (2,))
    assert review.keep_original_import_title()
    select_source_rows(review, (2, 3, 4))
    eligible, excluded = review._batch_title_candidates()
    assert eligible == {3: "Bulk Beta"}
    assert set(excluded) == {2, 4}
    captured = []
    monkeypatch.setattr(review, "_confirm_bulk_title_preview",
                        lambda p, e: captured.append((dict(p), dict(e))) or True)
    assert review.accept_selected_suggested_titles()
    assert review.draft.display_title_changes() == {3: "Bulk Beta"}
    assert review.auto_review_ui.title_actions[2] == "kept"
    assert captured[0][0] == {3: "Bulk Beta"}
    # A separate Review Later decision must also be excluded, not replaced.
    select_source_rows(review, (3,))
    assert review.defer_import_title()
    select_source_rows(review, (2, 3))
    eligible, excluded = review._batch_title_candidates()
    assert not eligible and set(excluded) == {2, 3}
    assert not review.batch_title_button.isEnabled()
    assert not LibraryDatabase(db).list_games()


def test_filter_and_select_all_only_targets_visible_suggested_rows(host, monkeypatch):
    review, db, root = host
    review.load_file(source_file(root / "source.csv"))
    selector = review.auto_review_ui.filter_combo
    index = selector.findData("title_recommendation")
    assert index >= 0
    selector.setCurrentIndex(index)
    assert review.filter.rowCount() == 2
    review.table.selectAll()  # GUI Ctrl+A on this filtered table is equivalent.
    assert review._selected_source_rows() == (2, 3)
    monkeypatch.setattr(review, "_confirm_bulk_title_preview", lambda *_: True)
    assert review.accept_selected_suggested_titles()
    assert set(review.draft.display_title_changes()) == {2, 3}
    assert 4 not in review.draft.display_title_changes()
    assert not LibraryDatabase(db).list_games()


def test_backend_batch_validation_rolls_back_all_pending_titles(host):
    review, db, root = host
    review.load_file(source_file(root / "source.csv"))
    review.draft.set_display_title(2, "Custom Alpha")
    previous = review.draft.display_title_changes()
    with pytest.raises(ValueError, match="source row"):
        review.draft.set_display_titles({2: "Bulk Alpha", 3: "Bulk Alpha"})
    assert review.draft.display_title_changes() == previous
    assert not LibraryDatabase(db).list_games()
    assert not (root / "backups").exists()


def test_changing_spreadsheets_discards_bulk_state(host, monkeypatch):
    review, db, root = host
    review.load_file(source_file(root / "one.csv"))
    select_source_rows(review, (2, 3))
    monkeypatch.setattr(review, "_confirm_bulk_title_preview", lambda *_: True)
    assert review.accept_selected_suggested_titles()
    review.load_file(source_file(root / "two.csv", [("Second File", "PS5", "No")]))
    assert review.draft.display_title_changes() == {}
    assert not review.auto_review_ui.title_actions
    assert review._selected_source_rows() == ()
    assert review.batch_title_bar.isHidden()
    assert not LibraryDatabase(db).list_games()


def test_scrollable_confirmation_shows_all_titles_and_exclusions(host, monkeypatch):
    review, db, root = host
    review.load_file(source_file(root / "source.csv"))
    select_source_rows(review, (2, 3, 4))
    captured = []
    def intercept(dialog):
        box = dialog.findChild(QPlainTextEdit, "bulkImportTitlePreview")
        assert box and box.isReadOnly()
        captured.append(box.toPlainText())
        return QDialog.DialogCode.Rejected
    monkeypatch.setattr(QDialog, "exec", intercept)
    assert not review.accept_selected_suggested_titles()
    assert len(captured) == 1
    assert "Original: Bulk Alpha (PS5)" in captured[0]
    assert "Suggested: Bulk Beta" in captured[0]
    assert "Row 4: No automatic title suggestion" in captured[0]
    assert not LibraryDatabase(db).list_games()
