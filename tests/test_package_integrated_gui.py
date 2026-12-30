"""Qt acceptance checks: package scan, atomic final import, viewer and non-package paths."""
from __future__ import annotations

import csv
import os
import sqlite3
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from game_archive_manager.library.import_workflow_demo import prepare_demo_environment
from game_archive_manager.library.import_workflow_view import ExecutableImportReviewPanel
from game_archive_manager.library.package_intelligence import HEADINGS
from game_archive_manager.library.package_database import read_package_tree
from game_archive_manager.library.connected_view import ConnectedLibraryPanel


@pytest.fixture
def setup(tmp_path):
    app=QApplication.instance() or QApplication([])
    db,_ = prepare_demo_environment(tmp_path)
    panel=ExecutableImportReviewPanel(db,tmp_path/'backups')
    yield panel, db, tmp_path
    panel.close()


def make_csv(folder, rows):
    source=folder/'package_master.csv'
    with source.open('w',encoding='utf-8',newline='') as stream:
        w=csv.writer(stream);w.writerow(HEADINGS);w.writerows(rows)
    return source


def test_package_parent_auto_resolves_without_database_write(setup):
    panel,db,folder=setup
    csvfile=make_csv(folder,[('Bundle','PS5','','Alpha | Beta','2','Yes','No')])
    panel.load_file(csvfile)
    panel.auto_review_ui.scan()
    assert panel.auto_review_ui.package_approval.ready
    assert panel.draft.decision_for(2).action=='skip'
    assert panel.draft.summary().unresolved==0
    assert panel.model.data(panel.model.index(0,5),Qt.ItemDataRole.DisplayRole)=='Mapped as Collection'
    assert panel.execute_button.isEnabled()
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT 1 FROM sqlite_master WHERE name='archive_packages'").fetchone() is None
    assert not (folder/'backups').exists()


def test_final_confirmation_imports_children_and_package(setup,monkeypatch):
    panel,db,folder=setup
    panel.load_file(make_csv(folder,[('Bundle','PS5','','Alpha | Beta','2','Yes','Yes')]))
    panel.auto_review_ui.scan()
    monkeypatch.setattr(QMessageBox,'question',lambda *a,**k: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QDialog, 'exec', lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(QMessageBox,'information',lambda *a,**k: QMessageBox.StandardButton.Ok)
    assert panel.execute_import()
    assert panel._finalized
    saved=read_package_tree(db)
    assert len(saved)==1 and {x['title'] for x in saved[0]['children']}=={'Alpha','Beta'}
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT count(*) FROM games WHERE title='Bundle'").fetchone()[0]==0
        assert c.execute("SELECT count(*) FROM digital_records WHERE origin='imported'").fetchone()[0]==2
    assert (folder/'backups').exists()


def test_declining_final_confirmation_never_creates_package(setup,monkeypatch):
    panel,db,folder=setup
    panel.load_file(make_csv(folder,[('Bundle','PS5','','Alpha | Beta','2','Yes','No')]))
    panel.auto_review_ui.scan()
    monkeypatch.setattr(QMessageBox,'question',lambda *a,**k: QMessageBox.StandardButton.No)
    monkeypatch.setattr(QDialog, 'exec', lambda self: QDialog.DialogCode.Rejected)
    assert not panel.execute_import()
    assert not panel._finalized
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT 1 FROM sqlite_master WHERE name='archive_packages'").fetchone() is None
    assert not (folder/'backups').exists()


def test_repeated_group_works_with_bulk_game_approval(setup,monkeypatch):
    panel,db,folder=setup
    panel.load_file(make_csv(folder,[('A','PS4','Collection','','1','Yes','No'),
                                     ('B','PS4','Collection','','1','Yes','No')]))
    report=panel.auto_review_ui.scan()
    assert report is not None
    assert panel.auto_review_ui.package_approval.ready
    monkeypatch.setattr(QMessageBox,'question',lambda *a,**k: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QDialog, 'exec', lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(QMessageBox,'information',lambda *a,**k: QMessageBox.StandardButton.Ok)
    # Repeated column-I members are explicitly classified as safe and
    # preapproved in memory by Auto Review; no second per-game step.
    assert panel.draft.decision_for(2).action=='create_game'
    assert panel.draft.decision_for(3).action=='create_game'
    assert panel.auto_review_ui.approve_all_safe()==0
    assert panel.execute_import()
    assert {x['title'] for x in read_package_tree(db)[0]['children']}=={'A','B'}


def test_reload_discards_previous_package_plan(setup):
    panel,db,folder=setup
    panel.load_file(make_csv(folder,[('Bundle','PS5','','Alpha | Beta','2','Yes','No')]))
    panel.auto_review_ui.scan()
    single=folder/'single.csv'
    with single.open('w',newline='',encoding='utf-8') as f:
        w=csv.writer(f);w.writerow(['Game Title','Preferred Platform','Downloaded / Archived']);w.writerow(['Plain Game','PS2','No'])
    panel.load_file(single)
    assert panel.auto_review_ui.package_approval is None
    panel.auto_review_ui.scan()
    assert panel.auto_review_ui.package_approval is None


def test_main_library_has_collections_button(setup):
    panel,db,folder=setup
    home=ConnectedLibraryPanel(development_path=db)
    assert home.packages_button.isEnabled()
    assert home.open_saved_collections()
    assert home._packages_window is not None
    home._packages_window.close()
    home.close()


def test_import_button_still_read_only_for_other_library(setup,tmp_path):
    panel,db,folder=setup
    home=ConnectedLibraryPanel(development_path=db)
    assert home.packages_button.isEnabled()
    # Connecting a different library must not enable its import button.
    second=folder/'other.sqlite3'
    with sqlite3.connect(db) as src,sqlite3.connect(second) as dst:src.backup(dst)
    assert home.open_database(second)
    assert home.packages_button.isEnabled()
    assert not home.import_button.isEnabled()
    home.close()
