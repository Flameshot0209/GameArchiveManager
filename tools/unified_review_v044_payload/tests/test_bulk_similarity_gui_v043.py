"""Offscreen GUI regression: safe source-only fuzzy titles resolve during Auto Review."""
from __future__ import annotations
import csv
import os
import sqlite3
import pytest

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
pytest.importorskip('PySide6')
from PySide6.QtWidgets import QApplication, QMessageBox
from game_archive_manager.library.import_workflow_demo import prepare_demo_environment
from game_archive_manager.library.import_workflow_view import ExecutableImportReviewPanel
from game_archive_manager.library.package_intelligence import HEADINGS


def row(title, platform='PS3', status='No'):
    return (title, platform, '', '', '1', 'Yes', status)


@pytest.fixture
def setup(tmp_path):
    app = QApplication.instance() or QApplication([])
    database, _ = prepare_demo_environment(tmp_path)
    panel = ExecutableImportReviewPanel(database, tmp_path/'backups')
    source = tmp_path/'games.csv'
    yield panel, database, source, tmp_path
    panel.close()


def load(panel, source, rows):
    with source.open('w', encoding='utf-8', newline='') as file:
        writer = csv.writer(file)
        writer.writerow(HEADINGS)
        writer.writerows(rows)
    panel.load_file(source)
    return panel.auto_review_ui.scan()


def test_scan_approves_distinct_similar_source_titles_without_database_write(setup):
    panel, db, source, folder = setup
    report = load(panel, source, [row('Hyperdimension Neptunia'), row('Hyperdimension Neptunia mk2')])
    assert report is not None
    assert not hasattr(panel.auto_review_ui, 'similar_button')
    assert panel.draft.summary().unresolved == 0
    assert panel.draft.decision_for(2).action == 'create_game'
    assert panel.draft.decision_for(3).action == 'create_game'
    assert 'Approved as Separate Game' in panel.model._auto_review_labels[2]
    with sqlite3.connect(db) as connection:
        assert connection.execute('SELECT COUNT(*) FROM games').fetchone()[0] == 1
    assert not (folder/'backups').exists()


def test_repeat_scan_does_not_erase_decisions(setup):
    panel, db, source, folder = setup
    load(panel, source, [row('Hyperdimension Neptunia'), row('Hyperdimension Neptunia mk2')])
    panel.auto_review_ui.scan()
    assert panel.draft.summary().unresolved == 0
    assert panel.draft.decision_for(2).action == 'create_game'
    assert panel.draft.decision_for(3).action == 'create_game'


def test_manual_skip_is_never_overwritten(setup):
    panel, db, source, folder = setup
    with source.open('w', encoding='utf-8', newline='') as file:
        writer = csv.writer(file)
        writer.writerow(HEADINGS)
        writer.writerows([row('Hyperdimension Neptunia'), row('Hyperdimension Neptunia mk2')])
    panel.load_file(source)
    panel.draft.skip(2)
    panel.session.skip(2)
    panel.auto_review_ui.scan()
    assert panel.draft.decision_for(2).action == 'skip'
    assert panel.draft.decision_for(3).action == 'create_game'


def test_exact_duplicates_cannot_be_auto_approved(setup):
    panel, db, source, folder = setup
    load(panel, source, [row('Same Game'), row('same GAME')])
    assert panel.draft.decision_for(2) is None
    assert panel.draft.decision_for(3) is None


def test_failed_auto_approval_rolls_back_entire_similar_batch(setup, monkeypatch):
    panel, db, source, folder = setup
    with source.open('w', encoding='utf-8', newline='') as file:
        writer = csv.writer(file)
        writer.writerow(HEADINGS)
        writer.writerows([row('Hyperdimension Neptunia'), row('Hyperdimension Neptunia mk2')])
    panel.load_file(source)
    monkeypatch.setattr(QMessageBox, 'warning', lambda *a, **kw: QMessageBox.StandardButton.Ok)
    original = panel.session.approve_new
    def fail_second(number):
        if number == 3:
            raise ValueError('Injected failure')
        return original(number)
    monkeypatch.setattr(panel.session, 'approve_new', fail_second)
    panel.auto_review_ui.scan()
    assert panel.draft.decision_for(2) is None
    assert panel.draft.decision_for(3) is None
    assert not (folder/'backups').exists()
