"""Qt acceptance tests for Auto Review GUI. All databases live under tmp_path."""
from __future__ import annotations

import csv
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.import_workflow_demo import prepare_demo_environment
from game_archive_manager.library.import_workflow_view import ExecutableImportReviewPanel
from game_archive_manager.library.auto_review import (NEW_GAME, EXACT_VERSION,
                                                       OTHER_PLATFORM, SOURCE_REVIEW)


@pytest.fixture
def review(tmp_path):
    app = QApplication.instance() or QApplication([])
    db, file = prepare_demo_environment(tmp_path)
    panel = ExecutableImportReviewPanel(db, tmp_path / "backups")
    panel.load_file(file)
    yield panel, db, file, tmp_path
    panel.close()


def select(panel, number):
    idx = next(i for i, row in enumerate(panel.session.plan.rows)
               if row.source_row == number)
    proxy_idx = panel.filter.mapFromSource(panel.model.index(idx, 0))
    assert proxy_idx.isValid()
    panel.table.setCurrentIndex(proxy_idx)
    panel.table.selectRow(proxy_idx.row())


def choose_category(panel, category):
    ui = panel.auto_review_ui
    index = ui.filter_combo.findData(category)
    assert index >= 0
    ui.filter_combo.setCurrentIndex(index)


def answer(monkeypatch, response):
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: response)
    monkeypatch.setattr(
        QDialog, "exec", lambda self: (QDialog.DialogCode.Accepted
                                      if response == QMessageBox.StandardButton.Yes
                                      else QDialog.DialogCode.Rejected))
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)


def test_controls_present_but_never_auto_approve(review):
    p, db, _, folder = review
    ui = p.auto_review_ui
    assert ui.scan_button.objectName() == "scanImportAutomatically"
    assert ui.bulk_button.objectName() == "approveSafeNewGamesBulk"
    assert not ui.bulk_button.isEnabled()
    assert p.draft.summary().unresolved == 4
    assert len(LibraryDatabase(db).list_games()) == 1
    assert not (folder / "backups").exists()


def test_scan_classifies_existing_other_platform_and_compilation(review):
    p, db, _, folder = review
    report = p.auto_review_ui.scan()
    assert report is not None
    assert report.summary() == {"total": 4, "safe_new": 1, "exact_version": 1,
                                "other_platform": 1, "similar_title": 0, "source_review": 1}
    assert report.safe_new_rows == (4,)
    assert p.draft.summary().unresolved == 4
    assert not p.execute_button.isEnabled()
    assert len(LibraryDatabase(db).list_games()) == 1
    assert not (folder / "backups").exists()


@pytest.mark.parametrize("category,count", [
    ("all", 4), (NEW_GAME, 1), (EXACT_VERSION, 1),
    (OTHER_PLATFORM, 1), (SOURCE_REVIEW, 1),
    ("attention", 3), ("unresolved", 4),
])
def test_category_filtering(review, category, count):
    p, *_ = review
    p.auto_review_ui.scan()
    choose_category(p, category)
    assert p.filter.rowCount() == count


def test_text_search_and_category_filter_combine(review):
    p, *_ = review
    p.auto_review_ui.scan()
    choose_category(p, "attention")
    p.search.setText("Example Adventure")
    assert p.filter.rowCount() == 2
    p.search.setText("Example Puzzle")
    assert p.filter.rowCount() == 0
    p.search.clear()
    assert p.filter.rowCount() == 3


def test_declining_bulk_approval_retains_unresolved_rows(review, monkeypatch):
    p, db, _, folder = review
    p.auto_review_ui.scan()
    answer(monkeypatch, QMessageBox.StandardButton.No)
    assert p.auto_review_ui.approve_all_safe() == 0
    assert p.draft.summary().unresolved == 4
    assert len(LibraryDatabase(db).list_games()) == 1
    assert not (folder / "backups").exists()


def test_bulk_approves_only_safe_new_game_and_does_not_import(review, monkeypatch):
    p, db, _, folder = review
    p.auto_review_ui.scan()
    answer(monkeypatch, QMessageBox.StandardButton.Yes)
    assert p.auto_review_ui.approve_all_safe() == 1
    assert p.draft.decision_for(4).action == "create_game"
    assert p.session.action_for(4) == "create_game"
    assert all(p.draft.decision_for(n) is None for n in (2, 3, 5))
    assert p.draft.summary().unresolved == 3
    assert not p.execute_button.isEnabled()
    assert len(LibraryDatabase(db).list_games()) == 1
    assert not (folder / "backups").exists()
    assert p.auto_review_ui.approve_all_safe() == 0


def test_bulk_never_overwrites_manual_skip(review, monkeypatch):
    p, *_ = review
    select(p, 4)
    assert p.skip_selected()
    p.auto_review_ui.scan()
    answer(monkeypatch, QMessageBox.StandardButton.Yes)
    assert p.auto_review_ui.approve_all_safe() == 0
    assert p.draft.decision_for(4).action == "skip"


def test_selected_row_explains_recommendation(review):
    p, *_ = review
    p.auto_review_ui.scan()
    select(p, 3)
    assert "Auto Review:" in p.details.toPlainText()
    assert "different console" in p.details.toPlainText().lower()


def test_reloading_spreadsheet_discards_old_report_and_decisions(review, monkeypatch):
    p, _, source, _ = review
    p.auto_review_ui.scan()
    answer(monkeypatch, QMessageBox.StandardButton.Yes)
    assert p.auto_review_ui.approve_all_safe() == 1
    choose_category(p, NEW_GAME)
    p.load_file(source)
    assert p.auto_review_ui.proxy.report is None
    assert p.auto_review_ui.filter_combo.currentData() == "all"
    assert not p.auto_review_ui.bulk_button.isEnabled()
    assert p.draft.summary().unresolved == 4


def test_single_manual_approval_refreshes_unresolved_filter(review):
    p, *_ = review
    p.auto_review_ui.scan()
    choose_category(p, "unresolved")
    assert p.filter.rowCount() == 4
    select(p, 4)
    assert p.approve_selected()
    assert p.filter.rowCount() == 3
    assert p.draft.decision_for(4).action == "create_game"


def test_large_safe_bulk_import_is_in_memory_only(review, monkeypatch):
    p, db, _, folder = review
    source = folder / "bulk_1000_games.csv"
    with source.open("w", encoding="utf-8", newline="") as handle:
        w = csv.writer(handle)
        w.writerow(("Game Title", "Preferred Platform", "Downloaded / Archived"))
        w.writerows((f"GameCode{index:07d}", "PSP", "No") for index in range(1000))
    p.load_file(source)
    report = p.auto_review_ui.scan()
    assert report.summary()["safe_new"] == 1000
    answer(monkeypatch, QMessageBox.StandardButton.Yes)
    assert p.auto_review_ui.approve_all_safe() == 1000
    assert p.draft.summary().ready
    assert p.execute_button.isEnabled()  # Final confirmation still required.
    assert len(LibraryDatabase(db).list_games()) == 1
    assert not (folder / "backups").exists()


def test_confirmation_is_still_required_after_bulk_approval(review, monkeypatch):
    p, db, _, folder = review
    p.auto_review_ui.scan()
    answer(monkeypatch, QMessageBox.StandardButton.Yes)
    assert p.auto_review_ui.approve_all_safe() == 1
    select(p, 2)
    assert p.skip_selected()
    select(p, 3)
    assert p.skip_selected()
    select(p, 5)
    assert p.skip_selected()
    assert p.execute_button.isEnabled()
    answer(monkeypatch, QMessageBox.StandardButton.No)
    assert not p.execute_import()
    assert len(LibraryDatabase(db).list_games()) == 1
    assert not (folder / "backups").exists()


def test_committing_still_uses_existing_transactional_import(review, monkeypatch):
    p, db, _, folder = review
    p.auto_review_ui.scan()
    answer(monkeypatch, QMessageBox.StandardButton.Yes)
    assert p.auto_review_ui.approve_all_safe() == 1
    for number in (2, 3, 5):
        select(p, number)
        assert p.skip_selected()
    assert p.execute_import()
    assert len(LibraryDatabase(db).list_games()) == 2
    assert len(list((folder / "backups").glob("*"))) == 1
    assert not p.auto_review_ui.scan_button.isEnabled()
    assert not p.auto_review_ui.bulk_button.isEnabled()


def test_non_gui_confirmation_checks_still_govern_bulk(review, monkeypatch):
    p, _, _, _ = review
    p.auto_review_ui.scan()
    answer(monkeypatch, QMessageBox.StandardButton.Yes)
    assert p.auto_review_ui.approve_all_safe() == 1
    with pytest.raises((PermissionError, ValueError)):
        p.draft.execute(confirmed=False)


def test_bulk_approval_rolls_back_if_bridge_rejects_one(review, monkeypatch):
    p, db, _, folder = review
    source = folder / "three.csv"
    source.write_text("Game Title,Preferred Platform,Downloaded / Archived\n"
                      "AAA001,PSP,No\nBBB002,PSP,No\nCCC003,PSP,No\n", encoding="utf-8")
    p.load_file(source)
    assert p.auto_review_ui.scan().summary()["safe_new"] == 3
    original = p.draft.create_new
    def break_second(number):
        if number == 3:
            raise ValueError("Simulated bridge validation failure")
        return original(number)
    monkeypatch.setattr(p.draft, "create_new", break_second)
    answer(monkeypatch, QMessageBox.StandardButton.Yes)
    assert p.auto_review_ui.approve_all_safe() == 0
    assert p.draft.summary().unresolved == 3
    assert p.session.summary().unresolved == 3
    assert len(LibraryDatabase(db).list_games()) == 1
    assert not (folder / "backups").exists()

def test_production_repeat_import_is_accessible_and_noop(review, monkeypatch):
    _, db, _, folder = review
    source = folder / "repeat.csv"
    with source.open("w", newline="", encoding="utf-8") as stream:
        csv.writer(stream).writerows([["Game Title", "Preferred Platform", "Downloaded / Archived"],
                                     ["Distinct New Puzzle", "PS2", "No"]])
    panel = ExecutableImportReviewPanel(db, folder / "repeat_backups", auto_review_on_load=True)
    answer(monkeypatch, QMessageBox.StandardButton.Yes)
    panel.load_file(source)
    assert panel.draft.summary().ready
    assert panel.execute_import()
    assert panel.execute_button.isEnabled()
    count = len(LibraryDatabase(db).list_games())
    assert not panel.execute_import()
    panel.load_file(source)
    assert panel.draft.summary().ready
    assert "previously imported" in panel.summary_label.text()
    assert panel.execute_import()
    assert len(LibraryDatabase(db).list_games()) == count
    panel.close()
