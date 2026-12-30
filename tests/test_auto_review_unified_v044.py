"""Offscreen regression for unified review and truthful collection counting."""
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


def row(title, console='PS3', covered='', count='1'):
    return (title, console, '', covered, count, 'Yes', 'No')


@pytest.fixture
def panel(tmp_path):
    app = QApplication.instance() or QApplication([])
    db, _ = prepare_demo_environment(tmp_path)
    widget = ExecutableImportReviewPanel(db, tmp_path / 'backups')
    yield widget, db, tmp_path
    widget.close()


def load(widget, folder, rows):
    file = folder / 'games.csv'
    with file.open('w', newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        writer.writerow(HEADINGS)
        writer.writerows(rows)
    widget.load_file(file)
    return widget.auto_review_ui.scan()


def test_source_only_similar_decisions_happen_in_one_scan(panel):
    widget, _, folder = panel
    load(widget, folder, [row('Shining Force EXA'), row('Shining Force Neo')])
    assert widget.draft.summary().ready
    assert all(widget.draft.decision_for(n).action == 'create_game' for n in (2, 3))
    assert widget.auto_review_ui.similar_auto_approved == {2, 3}
    assert 'Similar source titles auto-approved separately: 2' in widget.auto_review_ui.status.text()


def test_collection_container_not_shown_as_skipped_game(panel, monkeypatch):
    widget, _, folder = panel
    load(widget, folder, [row('Example Collection', 'PS4', 'A | B', '2')])
    assert widget.draft.decision_for(2).action == 'skip'  # transaction bookkeeping
    assert widget._mapped_collection_count() == 1
    assert '0 skipped games' in widget.summary_label.text()
    assert '1 collection containers mapped' in widget.summary_label.text()
    output = []
    monkeypatch.setattr(QMessageBox, 'information', lambda *a, **kw: output.append(a[2]))
    widget.show_summary()
    assert 'Collection containers mapped: 1' in output[0]
    assert 'Actually skipped game rows: 0' in output[0]


def test_manual_skip_still_counted_as_actual_skip(panel):
    widget, _, folder = panel
    load(widget, folder, [row('Example Collection', 'PS4', 'A | B', '2'), row('Completely New', 'GBA')])
    widget.draft.skip(3)
    widget.session.skip(3)
    widget._refresh_summary()
    assert widget._mapped_collection_count() == 1
    assert '1 skipped games' in widget.summary_label.text()


def test_scan_does_not_write_database_or_create_backup(panel):
    widget, db, folder = panel
    load(widget, folder, [row('Shining Force EXA'), row('Shining Force Neo')])
    assert widget.draft.summary().ready
    assert not (folder/'backups').exists()
    with sqlite3.connect(db) as c:
        assert c.execute('SELECT COUNT(*) FROM games').fetchone()[0] == 1


def test_ambiguous_existing_library_match_is_left_unapproved(panel):
    widget, db, folder = panel
    load(widget, folder, [row('Example Adventure'), row('Example Adventure Remake')])
    assert widget.draft.decision_for(2) is None  # Existing record always needs explicit matching


def test_collection_and_similar_games_can_be_reviewed_together(panel):
    widget, _, folder = panel
    load(widget, folder, [row('Example Collection', 'PS4', 'A | B', '2'),
                          row('Hyperdimension Neptunia'), row('Hyperdimension Neptunia mk2')])
    assert widget._mapped_collection_count() == 1
    assert widget.draft.decision_for(2).action == 'skip'
    assert widget.draft.decision_for(3).action == 'create_game'
    assert widget.draft.decision_for(4).action == 'create_game'
    assert widget.draft.summary().ready
