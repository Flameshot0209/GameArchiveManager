"""Stage 3A regression tests: advice is automatic, visible and read-only."""
import csv
import os
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.main_import_dialog import DevelopmentLibraryImportDialog
from game_archive_manager.library.import_title_advice import suggest_import_titles


def row(n, title, platform="PS5", count="", covered="", resolution="proposed_new"):
    return SimpleNamespace(source_row=n, title_or_package=title, platform=platform,
                           covered_count=count, covered_games=covered, resolution=resolution)


def test_conservative_suggestions_preserve_editions_regions_and_source_names():
    plan = SimpleNamespace(rows=(
        row(2, "Persona 5 Royal (PS5)"),
        row(3, "Persona 5 Royal (USA)"),
        row(4, "Persona 5  Royal"),
        row(5, "Persona 5 Royal (Switch)"),
        row(6, "Two Games (PS5)", count="2"),
        row(7, "Hidden Package (PS5)"),
        row(8, "Invalid (PS5)", resolution="invalid"),
    ))
    result = suggest_import_titles(plan, collection_rows={7})
    assert set(result) == {2, 4}
    assert result[2].proposed_title == "Persona 5 Royal"
    assert result[2].original_title == "Persona 5 Royal (PS5)"
    assert result[4].proposed_title == "Persona 5 Royal"
    assert plan.rows[0].title_or_package == "Persona 5 Royal (PS5)"


@pytest.fixture
def host(tmp_path):
    app = QApplication.instance() or QApplication([])
    db = tmp_path / "library.sqlite3"
    LibraryDatabase(db).initialize()
    DigitalArchive(db).initialize()
    PhysicalCollection(db).initialize()
    dialog = DevelopmentLibraryImportDialog(db, tmp_path / "backups")
    yield dialog, db, tmp_path
    dialog.close()


def test_main_import_auto_flags_purple_title_suggestions_without_writing(host):
    dialog, db, root = host
    source = root / "titles.csv"
    with source.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("Game Title", "Preferred Platform", "Downloaded / Archived"))
        writer.writerows((
            ("Persona 5 Royal (PS5)", "PS5", "No"),
            ("Mario Kart DS", "DS", "No"),
        ))
    review = dialog.review
    review.load_file(source)
    ui = review.auto_review_ui
    assert ui.proxy.report is not None  # no scan button needed
    assert set(ui.title_suggestions) == {2}
    assert review.draft.summary().create == 2  # still safe draft approvals
    assert review.draft.plan.rows[0].title_or_package == "Persona 5 Royal (PS5)"
    assert "Title Suggested" in review.model.data(review.model.index(0, 6))
    assert review.model.data(review.model.index(0, 0), Qt.ItemDataRole.BackgroundRole) is not None
    assert review.model.data(review.model.index(1, 0), Qt.ItemDataRole.BackgroundRole) is None
    suggestion_idx = ui.filter_combo.findData("title_recommendation")
    assert suggestion_idx >= 0
    ui.filter_combo.setCurrentIndex(suggestion_idx)
    assert review.filter.rowCount() == 1
    review.table.selectRow(0)
    assert "Persona 5 Royal" in review.details.toPlainText()
    assert "Title suggestion" in review.details.toPlainText()
    assert not LibraryDatabase(db).list_games()
    assert not (root / "backups").exists()


def test_loading_new_file_clears_old_suggestion_and_filter(host):
    dialog, db, root = host
    first, second = root / "first.csv", root / "second.csv"
    first.write_text("Game Title,Preferred Platform,Downloaded / Archived\n"
                     "Persona 5 Royal (PS5),PS5,No\n", encoding="utf-8")
    second.write_text("Game Title,Preferred Platform,Downloaded / Archived\n"
                      "Mario Kart DS,DS,No\n", encoding="utf-8")
    review = dialog.review
    review.load_file(first)
    assert review.auto_review_ui.title_suggestions
    review.auto_review_ui.filter_combo.setCurrentIndex(
        review.auto_review_ui.filter_combo.findData("title_recommendation"))
    review.load_file(second)
    assert not review.auto_review_ui.title_suggestions
    assert review.auto_review_ui.filter_combo.currentData() == "all"
    assert review.filter.rowCount() == 1
    assert not LibraryDatabase(db).list_games()
