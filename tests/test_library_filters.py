from copy import deepcopy
from PySide6.QtWidgets import QApplication
from game_archive_manager.library.grid_view import MasterLibraryGrid
from game_archive_manager.library.grid_preview import DEMO_GAMES
from game_archive_manager.library.library_filters import facets, matches_filters, matches_record_filters, UNASSIGNED, collection_memberships

def test_group_or_category_and():
    rec={"versions":[{"id":"a","platform":"PS2","verified":False},
                     {"id":"b","platform":"DS","verified":True}],
         "collections":["Adventure","Favorites"]}
    values=facets(rec,{"a"})
    assert matches_filters(values,{"Console":{"PS3","PS2"},"Collections":{"Favorites"},"Archive status":{"Downloading"}})
    assert not matches_filters(values,{"Console":{"PS3"},"Collections":{"Favorites"}})
    assert not matches_filters(values,{"Collections":{UNASSIGNED}})
    assert matches_filters(facets({"versions":[]}),{"Collections":{UNASSIGNED}})

def test_shared_tree_tile_and_live_download_filter():
    app=QApplication.instance() or QApplication([])
    games=deepcopy(DEMO_GAMES)
    games[0]["collections"]=["Favorites"]
    grid=MasterLibraryGrid()
    grid.set_library(games)
    grid.filters.choose("Collections","Favorites",True)
    assert [not grid.tree.topLevelItem(i).isHidden() for i in range(grid.tree.topLevelItemCount())]==[True,False,False]
    assert sum(not grid.tiles.item(i).isHidden() for i in range(grid.tiles.count()))==1
    assert grid.tree.topLevelItem(0).text(5)=="Favorites"
    grid.filters.choose("Archive status","Downloading",True)
    assert grid.tree.topLevelItem(0).isHidden()
    grid.set_active_downloads({games[0]["versions"][0]["id"]})
    assert not grid.tree.topLevelItem(0).isHidden()
    assert grid.filters.text()=="Filters (2)"
    grid.filters.clear_all()
    assert all(not grid.tree.topLevelItem(i).isHidden() for i in range(grid.tree.topLevelItemCount()))
    grid.close()

def test_console_and_status_must_match_same_version():
    game={"versions":[{"platform":"PS2","verified":False},{"platform":"PS3","verified":True}]}
    assert not matches_record_filters(game,{"Console":{"PS2"},"Archive status":{"Verified"}})
    assert matches_record_filters(game,{"Console":{"PS3"},"Archive status":{"Verified"}})

def test_collection_membership_snapshot_distinct_and_multiple():
    import sqlite3
    with sqlite3.connect(":memory:") as db:
        assert collection_memberships(db)=={}
        db.executescript("""
        CREATE TABLE archive_packages(id,package_name);
        CREATE TABLE archive_package_members(package_id,version_id);
        CREATE TABLE game_versions(id,game_id);
        INSERT INTO archive_packages VALUES ('a','Favorites'),('b','Unassigned');
        INSERT INTO game_versions VALUES ('v1','g'),('v2','g');
        INSERT INTO archive_package_members VALUES ('a','v1'),('a','v2'),('b','v2');
        """)
        assert collection_memberships(db)=={"g":["Favorites","Unassigned"]}
        assert not matches_record_filters({"collections":["Unassigned"]},{"Collections":{UNASSIGNED}})


def test_filter_dialog_pending_apply_clear_cancel(monkeypatch):
    from PySide6.QtWidgets import QApplication,QDialog,QCheckBox,QPushButton
    from game_archive_manager.library.filter_button import FilterButton
    app=QApplication.instance() or QApplication([])
    button=FilterButton()
    button.set_options({"Console":{"PS2","PS3"},"Archive status":{"Verified"}})
    changed=[]
    button.changed.connect(lambda:changed.append(dict(button.selected)))
    def apply(dialog):
        checks={x.text():x for x in dialog.findChildren(QCheckBox)}
        checks["PS2"].click()
        checks["PS3"].click()
        checks["Verified"].click()
        assert button.selected=={} and not changed
        next(x for x in dialog.findChildren(QPushButton) if x.text()=="Apply Filters").click()
        return dialog.result()
    monkeypatch.setattr(QDialog,"exec",apply)
    button.click()
    assert button.selected=={"Console":{"PS2","PS3"},"Archive status":{"Verified"}}
    assert len(changed)==1 and button.text()=="Filters (3)"
    def clear_cancel(dialog):
        next(x for x in dialog.findChildren(QPushButton) if x.text()=="Clear Filters").click()
        assert not any(x.isChecked() for x in dialog.findChildren(QCheckBox))
        dialog.reject()
        return dialog.result()
    monkeypatch.setattr(QDialog,"exec",clear_cancel)
    button.click()
    assert len(changed)==1 and button.text()=="Filters (3)"
    def clear_apply(dialog):
        clear_cancel(dialog)
        dialog.accept()
        return dialog.result()
    monkeypatch.setattr(QDialog,"exec",clear_apply)
    button.click()
    assert button.selected=={} and len(changed)==2
