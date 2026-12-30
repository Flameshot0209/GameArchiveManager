"""Offscreen GUI regression: console matching does not bypass confirmation."""
from __future__ import annotations
import os,csv,sqlite3
import pytest
os.environ.setdefault('QT_QPA_PLATFORM','offscreen')
pytest.importorskip('PySide6')
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication,QDialog,QMessageBox
from game_archive_manager.library.import_workflow_demo import prepare_demo_environment
from game_archive_manager.library.import_workflow_view import ExecutableImportReviewPanel
from game_archive_manager.library.package_intelligence import HEADINGS


@pytest.fixture
def widget(tmp_path):
    app=QApplication.instance() or QApplication([])
    db,_=prepare_demo_environment(tmp_path)
    panel=ExecutableImportReviewPanel(db,tmp_path/'backups')
    yield panel,db,tmp_path
    panel.close()


def write(folder, rows, name='test.csv'):
    p=folder/name
    with p.open('w',encoding='utf-8',newline='') as f:
        w=csv.writer(f);w.writerow(HEADINGS);w.writerows(rows)
    return p


def row(title,platform,group='',covered='',count='1',storage='Yes',status='No'):
    return (title,platform,group,covered,count,storage,status)


def test_scan_groups_cross_console_titles_without_db_write(widget):
    panel,db,folder=widget
    panel.load_file(write(folder,[row('Sonic Colors (DS version)','DS'),row('Sonic Colors (Wii version)','Wii')]))
    report=panel.auto_review_ui.scan()
    assert report is not None
    assert len(panel.auto_review_ui.cross_console_groups)==1
    assert panel.draft.decision_for(2).action=='create_game'
    assert panel.draft.decision_for(3).action=='create_game'
    assert panel.draft.summary().unresolved==0
    assert 'Console Variant' in panel.model.data(panel.model.index(0,6),Qt.ItemDataRole.DisplayRole)
    assert not (folder/'backups').exists()
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT COUNT(*) FROM games WHERE title LIKE 'Sonic Colors%'").fetchone()[0]==0


def test_generic_csv_confirmed_creates_one_logical_game(widget,monkeypatch):
    panel,db,folder=widget
    panel.load_file(write(folder,[row('Sonic Colors (DS version)','DS'),row('Sonic Colors (Wii version)','Wii')]))
    panel.auto_review_ui.scan()
    monkeypatch.setattr(QMessageBox,'question',lambda *a,**kw: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QDialog, 'exec', lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(QMessageBox,'information',lambda *a,**kw: QMessageBox.StandardButton.Ok)
    assert panel.execute_import()
    with sqlite3.connect(db) as c:
        games=c.execute("SELECT id,title FROM games WHERE title='Sonic Colors'").fetchall()
        assert len(games)==1
        assert {r[0] for r in c.execute('SELECT platform FROM game_versions WHERE game_id=?',(games[0][0],))}=={'DS','Wii'}
    assert (folder/'backups').exists()


def test_no_final_confirmation_no_records(widget,monkeypatch):
    panel,db,folder=widget
    panel.load_file(write(folder,[row('N+ (DS version)','DS'),row('N+ (PSP version)','PSP')]))
    panel.auto_review_ui.scan()
    monkeypatch.setattr(QMessageBox,'question',lambda *a,**kw: QMessageBox.StandardButton.No)
    monkeypatch.setattr(QDialog, 'exec', lambda self: QDialog.DialogCode.Rejected)
    assert not panel.execute_import()
    assert not (folder/'backups').exists()
    with sqlite3.connect(db) as c:
        assert c.execute('SELECT COUNT(*) FROM games').fetchone()[0]==1


def test_manual_skip_prevents_auto_identity_group(widget):
    panel,db,folder=widget
    panel.load_file(write(folder,[row('Sonic Colors (DS version)','DS'),row('Sonic Colors (Wii version)','Wii')]))
    panel.draft.skip(2)
    panel.session.skip(2)
    panel.auto_review_ui.scan()
    assert panel.draft.decision_for(2).action=='skip'
    assert panel.draft.decision_for(3) is None


def test_existing_library_title_blocks_automatic_cross_console_group(widget):
    panel,db,folder=widget
    panel.load_file(write(folder,[row('Example Adventure (PS2 version)','PS2'),
                                  row('Example Adventure (PS3 version)','PS3')]))
    panel.auto_review_ui.scan()
    assert not panel.auto_review_ui.cross_console_groups
    assert panel.draft.decision_for(2) is None
    assert panel.draft.decision_for(3) is None


def test_package_and_console_version_import_together(widget,monkeypatch):
    panel,db,folder=widget
    panel.load_file(write(folder,[row('Demo Collection','PS5',covered='Alpha | Beta',count='2'),
                                  row('Sonic Colors (DS version)','DS'),
                                  row('Sonic Colors (Wii version)','Wii')]))
    panel.auto_review_ui.scan()
    assert panel.draft.decision_for(2).action=='skip'
    assert panel.draft.decision_for(3).action=='create_game'
    assert panel.draft.decision_for(4).action=='create_game'
    monkeypatch.setattr(QMessageBox,'question',lambda *a,**kw: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QDialog, 'exec', lambda self: QDialog.DialogCode.Accepted)
    monkeypatch.setattr(QMessageBox,'information',lambda *a,**kw: QMessageBox.StandardButton.Ok)
    assert panel.execute_import()
    with sqlite3.connect(db) as c:
        assert c.execute("SELECT COUNT(*) FROM games WHERE title='Sonic Colors'").fetchone()[0]==1
        assert c.execute('SELECT COUNT(*) FROM archive_package_members').fetchone()[0]==2


def test_grouped_rows_separate_from_unresolved_similar_matches(widget):
    panel,db,folder=widget
    panel.load_file(write(folder,[row('Sonic Colors (DS version)','DS'),
                                  row('Sonic Colors (Wii version)','Wii'),
                                  row('Silent Hill 2','PS2'),
                                  row('Silent Hill 2 Remake','PS5')]))
    report=panel.auto_review_ui.scan()
    assert len(panel.auto_review_ui.cross_console_groups)==1
    panel.auto_review_ui.proxy.set_category('console_group')
    assert panel.auto_review_ui.proxy.rowCount()==2
    panel.auto_review_ui.proxy.set_category('similar_title')
    assert panel.auto_review_ui.proxy.rowCount()==2
