"""Offscreen Qt checks for package-member automatic decisions."""
from __future__ import annotations
import os
import sqlite3
import pytest
import csv
from game_archive_manager.library.package_intelligence import HEADINGS

def source(tmp_path, rows):
    p = tmp_path / 'review.csv'
    with p.open('w', newline='', encoding='utf-8') as f:
        w = csv.writer(f)
        w.writerow(HEADINGS)
        w.writerows(rows)
    return p

def row(title, console='PS3', group='', covered='', count='1', status='No'):
    return (title, console, group, covered, count, 'Yes', status)


os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
PySide6 = pytest.importorskip('PySide6')
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox
from game_archive_manager.library.import_workflow_view import ExecutableImportReviewPanel
from game_archive_manager.library.import_workflow_demo import prepare_demo_environment
from game_archive_manager.library.package_database import read_package_tree


@pytest.fixture
def panel(tmp_path):
    app = QApplication.instance() or QApplication([])
    db, _ = prepare_demo_environment(tmp_path)
    widget = ExecutableImportReviewPanel(db, tmp_path / 'backups')
    yield widget, db, tmp_path
    widget.close()


def test_repeated_package_members_approved_during_scan_without_db_write(panel):
    widget, db, folder = panel
    widget.load_file(source(folder, [row('Alpha', group='Pack'), row('Beta', group='Pack')]))
    result = widget.auto_review_ui.scan()
    assert result.safe_new_rows == (2, 3)
    assert {n: widget.draft.decision_for(n).action for n in (2, 3)} == {2:'create_game',3:'create_game'}
    assert widget.draft.summary().ready
    assert widget.auto_review_ui.approve_all_safe() == 0
    assert not (folder/'backups').exists()
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 1


def test_package_scan_does_not_override_manual_decision(panel):
    widget, _, folder = panel
    widget.load_file(source(folder, [row('Alpha', group='Pack'), row('Beta', group='Pack')]))
    widget.draft.skip(2)
    widget.session.skip(2)
    widget.auto_review_ui.scan()
    assert widget.draft.decision_for(2).action == 'skip'
    assert widget.draft.decision_for(3).action == 'create_game'


def test_source_container_skipped_and_members_created_by_final_import(panel, monkeypatch):
    widget, db, folder = panel
    widget.load_file(source(folder, [row('Collection', 'PS4', covered='A | B', count='2')]))
    widget.auto_review_ui.scan()
    assert widget.draft.decision_for(2).action == 'skip'
    assert widget.draft.summary().ready
    assert not (folder/'backups').exists()
    monkeypatch.setattr(QMessageBox,'question', lambda *a, **k: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QDialog, 'exec', lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(QMessageBox,'information', lambda *a, **k: QMessageBox.StandardButton.Ok)
    assert widget.execute_import()
    assert {x['title'] for x in read_package_tree(db)[0]['children']} == {'A','B'}


def test_package_group_existing_same_console_version_requires_manual_review(panel):
    widget, _, folder = panel
    widget.load_file(source(folder, [row('Example Adventure','PS2',group='Pack'),row('New One','PS2',group='Pack')]))
    rep = widget.auto_review_ui.scan()
    assert rep is not None
    assert widget.draft.decision_for(2) is None
    assert widget.draft.decision_for(3).action == 'create_game'
    assert not widget.draft.summary().ready


def test_package_group_mismatched_consoles_not_auto_approved(panel):
    widget, _, folder = panel
    widget.load_file(source(folder, [row('Alpha','PS2',group='Pack'),row('Beta','PS3',group='Pack')]))
    widget.auto_review_ui.scan()
    assert widget.auto_review_ui.package_approval is None
    assert widget.draft.decision_for(2) is None
    assert widget.draft.decision_for(3) is None


def test_failed_automatic_member_approval_rolls_back_all_new_decisions(panel, monkeypatch):
    widget, _, folder = panel
    widget.load_file(source(folder, [row('Alpha',group='Pack'),row('Beta',group='Pack')]))
    original = widget.draft.create_new
    def fail_second(number):
        if number == 3:
            raise ValueError('deliberate test failure')
        return original(number)
    monkeypatch.setattr(widget.draft,'create_new',fail_second)
    monkeypatch.setattr(QMessageBox,'warning',lambda *a,**k: QMessageBox.StandardButton.Ok)
    widget.auto_review_ui.scan()
    assert widget.draft.decision_for(2) is None
    assert widget.draft.decision_for(3) is None
    assert widget.auto_review_ui.package_approval is None
