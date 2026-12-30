"""Qt read-only expandable package viewer tests (Windows/PySide6 required)."""
import csv
import sqlite3

import pytest

pytest.importorskip('PySide6')
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from game_archive_manager.library.package_database import prepare_package_draft, apply_approved_packages
from game_archive_manager.library.package_intelligence import HEADINGS
from game_archive_manager.library.package_tree_demo import _temporary_library
from game_archive_manager.library.package_tree_view import PackageTreeWindow

APP = QApplication.instance() or QApplication([])


@pytest.fixture
def populated(tmp_path):
    source=tmp_path/'sample.csv'
    with source.open('w',newline='',encoding='utf-8') as f:
        w=csv.writer(f);w.writerow(HEADINGS)
        w.writerow(['Collection','PS5','','A | B','2','Yes','Yes'])
        w.writerow(['Game C','GBA','Portable Anthology','','1','No','Downloading'])
        w.writerow(['Game D','GBA','Portable Anthology','','1','No','No'])
        w.writerow(['The Dark Spire','DS','Dark Spire, The','','1','Yes','Yes'])
    db=tmp_path/'data.sqlite3'
    _temporary_library(db)
    apply_approved_packages(prepare_package_draft(source),db,tmp_path/'backup',
                            confirmed=True,create_missing_games=True)
    return db


def test_package_parent_and_child_rows(populated):
    widget=PackageTreeWindow(populated)
    assert widget.table.topLevelItemCount()==2
    top=widget.table.topLevelItem(0)
    assert top.text(0)=='Collection'
    assert top.childCount()==2
    widget.close()


def test_read_only_search_for_child_expands_parent(populated):
    widget=PackageTreeWindow(populated)
    widget.search.setText('game c')
    assert widget.table.topLevelItem(0).isHidden()
    assert not widget.table.topLevelItem(1).isHidden()
    widget.search.clear()
    assert not widget.table.topLevelItem(0).isHidden()
    widget.close()


def test_child_details_include_package_and_historical_status(populated):
    widget=PackageTreeWindow(populated)
    child=widget.table.topLevelItem(1).child(0)
    widget.table.setCurrentItem(child)
    text=widget.details.toPlainText()
    assert 'Portable Anthology' in text and 'Downloading' in text
    widget.close()


def test_parent_details_distinguish_storage(populated):
    widget=PackageTreeWindow(populated)
    widget.table.setCurrentItem(widget.table.topLevelItem(0))
    text=widget.details.toPlainText()
    assert 'shared_candidate' in text and 'A (PS5)' in text
    assert 'does not prove' in text
    widget.close()


def test_window_resizable_and_columns_user_adjustable(populated):
    widget=PackageTreeWindow(populated)
    widget.resize(1400,900)
    widget.table.setColumnWidth(1,150)
    assert widget.width()==1400 and widget.table.columnWidth(1)==150
    widget.close()


def test_viewer_no_database_writes(populated):
    with sqlite3.connect(populated) as c:
        before=c.execute('select count(*) from archive_package_members').fetchone()[0]
    widget=PackageTreeWindow(populated)
    widget.search.setText('A')
    widget.table.setCurrentItem(widget.table.topLevelItem(0).child(0))
    widget.close()
    with sqlite3.connect(populated) as c:
        after=c.execute('select count(*) from archive_package_members').fetchone()[0]
    assert before==after


def test_single_game_release_alias_not_displayed_as_package(populated):
    widget=PackageTreeWindow(populated)
    assert widget.table.topLevelItemCount()==2
    assert all('Dark Spire' not in widget.table.topLevelItem(i).text(0)
               for i in range(widget.table.topLevelItemCount()))
    widget.close()


def test_empty_library_renders_without_error(tmp_path):
    db=tmp_path/'empty.sqlite3'
    _temporary_library(db)
    widget=PackageTreeWindow(db)
    assert widget.table.topLevelItemCount()==0
    widget.close()
