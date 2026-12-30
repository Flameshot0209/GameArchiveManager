"""Focused Qt checks for the resizable import reviewer (no production writes)."""
from __future__ import annotations

import csv
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QHeaderView, QSplitter

from game_archive_manager.library.import_review_view import ImportReviewPanel
from game_archive_manager.library.import_workflow_view import ExecutableImportReviewPanel
from game_archive_manager.library.import_workflow_demo import prepare_demo_environment


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def preview(app):
    widget = ImportReviewPanel()
    yield widget
    widget.close()


@pytest.fixture
def executable(app, tmp_path):
    db, csv_path = prepare_demo_environment(tmp_path)
    widget = ExecutableImportReviewPanel(db, tmp_path / "backups")
    widget.load_file(csv_path)
    yield widget, db, csv_path, tmp_path
    widget.close()


def test_table_and_details_are_splitter_children(preview):
    assert isinstance(preview.review_splitter, QSplitter)
    assert preview.review_splitter.objectName() == "importReviewSplitter"
    assert preview.review_splitter.widget(0) is preview.table
    assert preview.review_splitter.widget(1) is preview.details
    assert not preview.review_splitter.childrenCollapsible()


def test_details_are_not_fixed_at_95_pixels(preview):
    assert preview.details.minimumHeight() <= 60
    assert preview.details.maximumHeight() > 95
    assert preview.review_splitter.handleWidth() >= 6


def test_column_widths_are_interactive(preview):
    header = preview.table.horizontalHeader()
    assert all(
        header.sectionResizeMode(index) == QHeaderView.ResizeMode.Interactive
        for index in range(preview.model.columnCount())
    )
    old = preview.table.columnWidth(1)
    preview.table.setColumnWidth(1, old + 75)
    assert preview.table.columnWidth(1) == old + 75


def test_matching_options_start_collapsed(executable):
    widget, *_ = executable
    assert widget.match_controls.isHidden()
    assert not widget.match_toggle.isChecked()
    assert widget.draft.summary().unresolved == 4


def test_matching_controls_expand_and_collapse_without_changing_decisions(executable):
    widget, *_ = executable
    widget.match_toggle.click()
    assert widget.match_toggle.isChecked()
    assert not widget.match_controls.isHidden()
    widget.match_toggle.click()
    assert not widget.match_toggle.isChecked()
    assert widget.match_controls.isHidden()
    assert widget.draft.summary().unresolved == 4
    assert not widget.execute_button.isEnabled()


def test_existing_game_match_works_while_controls_collapsed(executable):
    widget, db, _, _ = executable
    from game_archive_manager.library.database import LibraryDatabase
    game = LibraryDatabase(db).list_games()[0]
    version = LibraryDatabase(db).list_versions(game["id"])[0]
    widget.table.selectRow(0)
    widget.version_combo.setCurrentIndex(widget.version_combo.findData(version["id"]))
    assert widget.match_selected()
    assert widget.draft.decision_for(2).action == "use_version"


def test_thousand_row_spreadsheet_stays_scrollable_without_bulk_approval(executable):
    widget, db, _csv, temp = executable
    large = temp / "1000_games.csv"
    with large.open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(("Game Title", "Preferred Platform", "Downloaded / Archived"))
        writer.writerows((f"Stress Test Game {i:04d}", "PSP", "No") for i in range(1000))
    widget.load_file(large)
    assert widget.model.rowCount() == 1000
    assert widget.filter.rowCount() == 1000
    assert widget.draft.summary().unresolved == 1000
    assert not widget.execute_button.isEnabled()
    widget.search.setText("Stress Test Game 0999")
    assert widget.filter.rowCount() == 1
    widget.search.clear()
    assert widget.filter.rowCount() == 1000
    from game_archive_manager.library.database import LibraryDatabase
    assert len(LibraryDatabase(db).list_games()) == 1


def test_layout_and_matching_toggle_do_not_modify_database(executable):
    widget, db, _, root = executable
    widget.match_toggle.click()
    widget.review_splitter.setSizes([550, 75])
    widget.match_toggle.click()
    from game_archive_manager.library.database import LibraryDatabase
    assert len(LibraryDatabase(db).list_games()) == 1
    assert not (root / "backups").exists()


# Stage 4: side-by-side spreadsheet and selected-game details.
def test_import_details_use_resizable_right_hand_panel(preview):
    from PySide6.QtCore import Qt

    splitter = preview.review_splitter
    assert splitter.orientation() == Qt.Orientation.Horizontal
    assert splitter.widget(0) is preview.table
    assert splitter.widget(1) is preview.details
    assert not splitter.childrenCollapsible()
    assert splitter.handleWidth() >= 6
    assert preview.table.minimumWidth() >= 360
    assert preview.details.minimumWidth() >= 210
    assert preview.details.lineWrapMode() == preview.details.LineWrapMode.WidgetWidth


def test_spreadsheet_scrolls_horizontally_when_detail_panel_uses_width(preview):
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QAbstractItemView

    assert preview.table.horizontalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
    assert preview.table.horizontalScrollMode() == QAbstractItemView.ScrollMode.ScrollPerPixel
    header = preview.table.horizontalHeader()
    assert header.stretchLastSection() is False
    assert header.sectionResizeMode(1) == QHeaderView.ResizeMode.Interactive


def test_resizing_side_panel_preserves_selected_source_information(executable):
    widget, database, _, root = executable
    widget.table.selectRow(0)
    before = widget.details.toPlainText()
    assert "Source row" in before
    widget.review_splitter.setSizes([520, 320])
    assert widget.details.toPlainText() == before
    assert not (root / "backups").exists()
