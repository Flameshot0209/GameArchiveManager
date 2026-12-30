"""Qt acceptance tests for the optional Auto Review classification column."""
from __future__ import annotations
import csv
import os
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from game_archive_manager.library.import_review_view import ImportReviewPanel
from game_archive_manager.library.import_workflow_demo import prepare_demo_environment
from game_archive_manager.library.import_workflow_view import ExecutableImportReviewPanel


@pytest.fixture
def gui(tmp_path):
    app = QApplication.instance() or QApplication([])
    db, source = prepare_demo_environment(tmp_path)
    panel = ExecutableImportReviewPanel(db, tmp_path/'backups')
    panel.load_file(source)
    yield panel, tmp_path
    panel.close()


def csv_file(tmp_path, rows):
    path=tmp_path/'intelligent.csv'
    with path.open('w',newline='',encoding='utf-8') as out:
        w=csv.writer(out)
        w.writerow(['Game Title','Platform','Downloaded / Archived'])
        w.writerows(rows)
    return path


def label(panel, row):
    index=next(i for i, r in enumerate(panel.session.plan.rows) if r.source_row==row)
    return panel.model.data(panel.model.index(index, 6), Qt.ItemDataRole.DisplayRole)


def test_independent_preview_remains_six_columns():
    app=QApplication.instance() or QApplication([])
    panel=ImportReviewPanel()
    assert panel.model.columnCount()==6
    panel.close()


def test_integrated_review_has_classification_column(gui):
    p,_=gui
    assert p.model.columnCount()==7
    assert p.model.headerData(6,Qt.Orientation.Horizontal)=='Auto Review'
    assert label(p,2)=='Not scanned'


def test_scan_displays_explained_categories(gui):
    p,_=gui
    assert p.auto_review_ui.scan() is not None
    assert label(p,2)=='Duplicate / Same Console'
    assert label(p,3)=='Other Console Version'
    assert label(p,4)=='Safe New'
    assert label(p,5)=='Source Needs Review'


def test_distinct_sequel_and_legacy_status_in_table(gui):
    p,folder=gui
    path=csv_file(folder,[('Portal','PS3','Yes'),('Portal 2','PS3','98%'),
                          ('Kingdom Hearts II','PS2','Downloading')])
    p.load_file(path)
    r=p.auto_review_ui.scan()
    assert r.safe_new_rows==(2,3,4)
    assert label(p,2)=='Distinct Sequel / Title'
    assert label(p,3)=='Distinct Sequel / Title'
    assert label(p,4)=='Safe New'
    assert p.session.plan.rows[1].original_status=='98%'
    tip=p.model.data(p.model.index(1,3),Qt.ItemDataRole.ToolTipRole)
    assert 'No legacy files will be deleted' in tip


def test_reloading_sheet_clears_previous_labels(gui):
    p, folder=gui
    p.auto_review_ui.scan()
    source=csv_file(folder,[('Different Game','PS2','No')])
    p.load_file(source)
    assert label(p,2)=='Not scanned'
    assert p.auto_review_ui.proxy.report is None


def test_bulk_sequels_stays_in_memory_until_confirmation(gui,monkeypatch):
    p,folder=gui
    p.load_file(csv_file(folder,[('Portal','PS3','Yes'),('Portal 2','PS3','98%')]))
    assert p.auto_review_ui.scan().safe_new_rows==(2,3)
    monkeypatch.setattr(QMessageBox,'question', lambda *a,**k: QMessageBox.StandardButton.Yes)
    assert p.auto_review_ui.approve_all_safe()==2
    assert p.draft.summary().create==2
    assert not (folder/'backups').exists()
    assert not p._finalized


def test_csv_unknown_still_requires_review(gui):
    p,folder=gui
    p.load_file(csv_file(folder,[('Unclear Game','PS2','???')]))
    report=p.auto_review_ui.scan()
    assert report.safe_new_rows==()
    assert label(p,2)=='Source Needs Review'
