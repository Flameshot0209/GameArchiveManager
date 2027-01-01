from PySide6.QtWidgets import QApplication,QMessageBox,QInputDialog,QDialog,QComboBox,QLineEdit
from PySide6.QtGui import QAction
from game_archive_manager.app import MainWindow
from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.library.acquisition_session import AcquisitionSession
from game_archive_manager.library.artwork_providers import ArtworkResolver
from game_archive_manager.library.application_title_storage import ApplicationTitleStorage
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection

def test_real_application_manual_actions_and_live_collection_sync(tmp_path,monkeypatch):
    app=QApplication.instance() or QApplication([])
    launch=tmp_path/"portable"
    launch.mkdir()
    layout=ApplicationLayout.portable(launch,create=True)
    db=LibraryDatabase(layout.library_database())
    db.initialize()
    DigitalArchive(layout.library_database()).initialize()
    PhysicalCollection(layout.library_database()).initialize()
    messages=[]
    monkeypatch.setattr(QMessageBox,"question",lambda *a,**k:QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox,"warning",lambda *a,**k:messages.append(a[2]) or QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox,"information",lambda *a,**k:QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QInputDialog,"getText",lambda *a,**k:("Favorites",True))
    def dialog_entry(dialog):
        if dialog.windowTitle()=="Add Game":
            _,title,platform,_=dialog.rows[0]
            title.setText("Manual GUI Puzzle")
            platform.setCurrentText("PlayStation 2")
        else:
            combos=dialog.findChildren(QComboBox)
            assert len(combos)==1
            combos[0].setCurrentText("PS3")
            assert len([line for line in dialog.findChildren(QLineEdit) if line.parent()==dialog])==1
        return QDialog.DialogCode.Accepted
    monkeypatch.setattr(QDialog,"exec",dialog_entry)
    with AcquisitionSession(layout=layout,destination=None,releases=(),access_rules=(),
            artwork_resolver=ArtworkResolver([],lambda *a,**k:b""),may_use_artwork=lambda _:False,
            max_download_bytes=4096,max_extracted_bytes=4096) as session:
        window=MainWindow(application_acquisition_session=session)
        panel=window.application_library_view.connected_panel
        window.show()
        try:
            assert panel.open_saved_collections()
            collections=panel._packages_window
            assert collections.table.topLevelItemCount()==0
            panel.manual_controls.add_button.click()
            assert not messages,messages
            game=db.list_games()[0]
            gid=game["id"]
            assert panel.grid.tree.topLevelItemCount()==1
            first=db.list_versions(gid)[0]["id"]
            menu=panel.manual_controls.menu(gid,first)
            menu.findChild(QAction,"contextNewCollection").trigger()
            assert not messages,messages
            assert panel.grid.tree.topLevelItem(0).text(5)=="Favorites"
            assert collections.table.topLevelItemCount()==1
            assert collections.table.topLevelItem(0).childCount()==1
            shared=panel._manual_storage()
            def no_reopen(*args,**kwargs):
                raise AssertionError("Shared editor recovery context was reopened")
            with monkeypatch.context() as patch:
                patch.setattr(ApplicationTitleStorage,"_adopt_receipt",no_reopen)
                assert panel.open_title_review()
                assert panel._manual_storage() is shared
            editor=panel._title_review_window
            assert editor._application_storage is shared
            editor.manual_controls.menu(gid).findChild(QAction,"contextAddVersion").trigger()
            assert not messages,messages
            second=next(v["id"] for v in db.list_versions(gid) if v["platform"]=="PS3")
            panel.manual_controls.menu(gid,second).findChild(QAction,"contextSetPreferred").trigger()
            assert not messages,messages
            assert panel.grid.tree.topLevelItem(0).text(1)=="PS3"
            assert editor.tree.topLevelItem(0).childCount()==2
            panel.grid.filters.choose("Collections","Favorites",True)
            assert not panel.grid.tree.topLevelItem(0).isHidden()
            editor.manual_controls.menu(gid).findChild(QAction,"contextCollectionMembership").trigger()
            assert not messages,messages
            assert collections.table.topLevelItem(0).childCount()==0
            assert panel.grid.tree.topLevelItem(0).isHidden()
            panel.grid.filters.clear_all()
            assert panel._manual_storage() is editor._application_storage
            # The stored receipt and all of its manual-operation backups reopen.
            reopened=ApplicationTitleStorage(layout,session=session,resume=True)
            assert len(reopened.operations)==5
            reopened.checked_advanced_target(reopened.database,reopened.backups)
            receipt=layout.directory("library")/"title-editor-session.json"
            original=receipt.read_bytes()
            receipt.write_bytes(original+b" ")
            import pytest
            with pytest.raises(ValueError,match="receipt changed"):
                shared.checked_advanced_target(shared.database,shared.backups)
            receipt.write_bytes(original)
            shared.checked_advanced_target(shared.database,shared.backups)
        finally:
            window.close()
            app.processEvents()


def test_manual_preference_changes_only_affected_rows(tmp_path,monkeypatch):
    from PySide6.QtCore import Qt
    app=QApplication.instance() or QApplication([])
    launch=tmp_path/"portable"; launch.mkdir()
    layout=ApplicationLayout.portable(launch,create=True)
    db=LibraryDatabase(layout.library_database()); db.initialize()
    DigitalArchive(layout.library_database()).initialize()
    PhysicalCollection(layout.library_database()).initialize()
    first=db.create_game("A Changed","PS2")
    extra=db.add_version(first,"PS3")
    untouched=db.create_game("B Unchanged","GBA")
    monkeypatch.setattr(QMessageBox,"question",lambda *a,**k:QMessageBox.StandardButton.Yes)
    with AcquisitionSession(layout=layout,destination=None,releases=(),access_rules=(),
            artwork_resolver=ArtworkResolver([],lambda *a,**k:b""),may_use_artwork=lambda _:False,
            max_download_bytes=4096,max_extracted_bytes=4096) as session:
        window=MainWindow(application_acquisition_session=session)
        panel=window.application_library_view.connected_panel
        window.show()
        try:
            assert panel.open_title_review()
            editor=panel._title_review_window
            role=Qt.ItemDataRole.UserRole
            keep=panel.grid.tree.topLevelItem(1)
            keep_tile=panel.grid.tiles.item(1)
            keep_editor=editor.tree.topLevelItem(1)
            keep.setExpanded(True); keep_editor.setExpanded(True)
            panel.grid.tree.setCurrentItem(keep)
            editor.tree.setCurrentItem(keep_editor)
            assert keep.data(0,role)==untouched
            def forbidden(*args,**kwargs): raise AssertionError("Full refresh")
            monkeypatch.setattr(panel,"refresh",forbidden)
            monkeypatch.setattr(panel.grid,"set_library",forbidden)
            monkeypatch.setattr(editor,"refresh",forbidden)
            monkeypatch.setattr(editor,"_refresh_recommendations",forbidden)
            assert panel.manual_controls.run("set_preferred",game_id=first,version_id=extra)
            assert panel.grid.tree.topLevelItem(0).text(1)=="PS3"
            assert panel.grid.tree.topLevelItem(1) is keep
            assert panel.grid.tiles.item(1) is keep_tile
            assert editor.tree.topLevelItem(1) is keep_editor
            assert keep.isExpanded() and keep_editor.isExpanded()
            assert panel.grid.tree.currentItem() is keep
            assert editor.tree.currentItem() is keep_editor
            assert editor._recommendations_dirty
            snapshot=session.adapter.load()
            assert session.adapter.load(game_id=first)==[r for r in snapshot if r["id"]==first]
            assert session.adapter.load(version_id=extra)==[r for r in snapshot if r["id"]==first]
            assert session.adapter.load(game_id="missing")==[]
            assert session.adapter.load(version_id="missing")==[]
        finally:
            window.close()
            app.processEvents()


def test_collection_workspace_rename_delete_and_live_filters(tmp_path,monkeypatch):
    app=QApplication.instance() or QApplication([])
    launch=tmp_path/"portable"; launch.mkdir()
    layout=ApplicationLayout.portable(launch,create=True)
    db=LibraryDatabase(layout.library_database()); db.initialize()
    DigitalArchive(layout.library_database()).initialize()
    PhysicalCollection(layout.library_database()).initialize()
    gid=db.create_game("Game","DS")
    monkeypatch.setattr(QMessageBox,"question",lambda *a,**k:QMessageBox.StandardButton.Yes)
    messages=[]
    monkeypatch.setattr(QMessageBox,"warning",lambda *a,**k:messages.append(a[2]) or QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QInputDialog,"getText",lambda *a,**k:("Renamed",True))
    with AcquisitionSession(layout=layout,destination=None,releases=(),access_rules=(),
            artwork_resolver=ArtworkResolver([],lambda *a,**k:b""),may_use_artwork=lambda _:False,
            max_download_bytes=4096,max_extracted_bytes=4096) as session:
        window=MainWindow(application_acquisition_session=session)
        panel=window.application_library_view.connected_panel
        window.show()
        try:
            assert panel.manual_controls.run("create_collection",game_id=gid,collection_name="Original")
            assert panel.open_saved_collections()
            collections=panel._packages_window
            assert panel.open_title_review()
            editor=panel._title_review_window
            panel.grid.filters.choose("Collections","Original",True)
            editor.filters.choose("Collections","Original",True)
            collections.table.topLevelItem(0).setExpanded(True)
            collections.table.setCurrentItem(collections.table.topLevelItem(0).child(0))
            assert collections.rename_collection.isEnabled()
            collections.rename_collection.click()
            assert not messages,messages
            assert collections.table.topLevelItem(0).text(0)=="Renamed"
            assert panel.grid.filters.selected["Collections"]=={"Renamed"}
            assert editor.filters.selected["Collections"]=={"Renamed"}
            assert panel.grid.tree.topLevelItem(0).text(5)=="Renamed"
            collections.table.setCurrentItem(collections.table.topLevelItem(0))
            assert collections.delete_collection.isEnabled()
            collections.delete_collection.click()
            assert not messages,messages
            assert collections.table.topLevelItemCount()==0
            assert not panel.grid.filters.selected["Collections"]
            assert not editor.filters.selected["Collections"]
            assert panel.grid.tree.topLevelItem(0).text(5)==""
            assert len(db.list_games())==1
        finally:
            window.close(); app.processEvents()

def test_real_application_removes_verified_catalog_not_archive(tmp_path,monkeypatch):
    app=QApplication.instance() or QApplication([])
    root=tmp_path/"portable"; root.mkdir()
    layout=ApplicationLayout.portable(root,create=True)
    path=layout.library_database()
    db=LibraryDatabase(path); db.initialize()
    digital=DigitalArchive(path); digital.initialize()
    PhysicalCollection(path).initialize()
    gid=db.create_game("Verified GUI fixture","DS"); vid=db.list_versions(gid)[0]["id"]
    archive=tmp_path/"game.bin"; archive.write_bytes(b"test archive")
    digital.verify_file(vid,archive)
    messages=[]; confirmations=[]
    def confirm(*args,**kwargs):
        confirmations.append(args[2]); return QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox,"question",confirm)
    monkeypatch.setattr(QMessageBox,"warning",lambda *a,**k:messages.append(a[2]) or QMessageBox.StandardButton.Ok)
    with AcquisitionSession(layout=layout,destination=None,releases=(),access_rules=(),
            artwork_resolver=ArtworkResolver([],lambda *a,**k:b""),may_use_artwork=lambda _:False,
            max_download_bytes=4096,max_extracted_bytes=4096,auto_artwork=False) as session:
        from test_local_artwork_cache import image_bytes
        from game_archive_manager.library.artwork_removal_recovery import CANCELLATION
        games=session.adapter.load()
        assignment=session.cache.preview_assignment(games,vid,image_bytes("red"),source_label="fixture.png")
        session.cache.assign(games,assignment,confirmed=True,front_cover_confirmed=True,rights_confirmed=True)
        history=session.cache.history(vid)
        session.artwork_pipeline.enqueue_artwork([vid])
        window=MainWindow(application_acquisition_session=session)
        panel=window.application_library_view.connected_panel
        window.show()
        try:
            assert panel.manual_controls.remove(gid),messages
            assert not messages and "No game files will be deleted" in confirmations[-1]
            assert not db.list_games() and panel.grid.tree.topLevelItemCount()==0
            assert archive.read_bytes()==b"test archive"
            assert session.cache.history(vid)==history
            assert session.artwork_pipeline.jobs()[0].error==CANCELLATION
            storage=panel._manual_storage()
            assert any("pre_deletion" in p.name for p in storage.operations)
        finally:
            window.close(); app.processEvents()

def test_context_menu_exec_defers_add_console_until_popup_closed(tmp_path,monkeypatch):
    from PySide6.QtCore import QTimer,Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QMenu
    app=QApplication.instance() or QApplication([])
    root=tmp_path/"portable";root.mkdir()
    layout=ApplicationLayout.portable(root,create=True);path=layout.library_database()
    db=LibraryDatabase(path);db.initialize()
    DigitalArchive(path).initialize();PhysicalCollection(path).initialize()
    gid=db.create_game("A Context Menu","PS2")
    other=db.create_game("B Unrelated","GBA")
    dialogs=[];messages=[];errors=[]
    monkeypatch.setattr(QMessageBox,"question",lambda *a,**k:QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox,"warning",lambda *a,**k:messages.append(a[2]) or QMessageBox.StandardButton.Ok)
    def dialog_entry(dialog):
        dialogs.append(dialog.windowTitle())
        assert QApplication.activePopupWidget() is None
        combo=dialog.findChild(QComboBox)
        combo.setCurrentText("PS3")
        return QDialog.DialogCode.Accepted
    monkeypatch.setattr(QDialog,"exec",dialog_entry)
    with AcquisitionSession(layout=layout,destination=None,releases=(),access_rules=(),
            artwork_resolver=ArtworkResolver([],lambda *a,**k:b""),may_use_artwork=lambda _:False,
            max_download_bytes=4096,max_extracted_bytes=4096,auto_artwork=False) as session:
        window=MainWindow(application_acquisition_session=session)
        panel=window.application_library_view.connected_panel
        window.show()
        try:
            assert panel.open_title_review()
            editor=panel._title_review_window
            with monkeypatch.context() as patch:
                def no_full_reload(*a, **k):
                    raise AssertionError("Opening Artwork repeated full catalog/cover admission")
                patch.setattr(session.cache, "load", no_full_reload)
                patch.setattr(session.adapter, "load", no_full_reload)
                assert panel.open_artwork_review()
            assert panel._artwork_review_window.cache is session.cache
            panel._close_artwork_review()
            assert session.cache.load(session.adapter.load()).images == {}
            assert panel.open_artwork_review()
            assert panel.open_pending_acquisition()
            panel.workspace_tabs.setCurrentWidget(panel.workspace_tabs.primary)
            app.processEvents()
            tree=panel.grid.tree
            unaffected=tree.topLevelItem(1)
            root_item=tree.topLevelItem(0)
            def select_menu_action():
                try:
                    menu=QApplication.activePopupWidget()
                    assert isinstance(menu,QMenu)
                    action=menu.findChild(QAction,"contextAddVersion")
                    assert action is not None and action.isEnabled()
                    QTest.mouseClick(menu,Qt.MouseButton.LeftButton,pos=menu.actionGeometry(action).center())
                except Exception as exc:
                    errors.append(exc)
                    if isinstance(QApplication.activePopupWidget(),QMenu):
                        QApplication.activePopupWidget().close()
            timer=QTimer();timer.setSingleShot(True)
            timer.timeout.connect(lambda: QApplication.activePopupWidget().close() if isinstance(QApplication.activePopupWidget(),QMenu) else None)
            timer.start(3000)
            QTimer.singleShot(0,select_menu_action)
            tree.customContextMenuRequested.emit(tree.visualItemRect(root_item).center())
            timer.stop()
            # The menu's nested loop has actually exited; its callback has not
            # yet run. The next event-loop turn performs the dialog and update.
            assert not dialogs and not errors,errors
            assert len(db.list_versions(gid))==1
            app.processEvents()
            assert dialogs==["Add Console Version"] and not messages,messages
            assert {v["platform"] for v in db.list_versions(gid)}=={"PS2","PS3"}
            assert tree.topLevelItem(1) is unaffected
            assert len(db.list_versions(other))==1
            assert editor.tree.topLevelItem(0).childCount()==2
        finally:
            window.close();app.processEvents()

def test_right_click_rename_and_editor_change_are_scoped_and_removable(tmp_path, monkeypatch):
    app=QApplication.instance() or QApplication([])
    root=tmp_path/"portable";root.mkdir()
    layout=ApplicationLayout.portable(root,create=True);path=layout.library_database()
    db=LibraryDatabase(path);db.initialize()
    DigitalArchive(path).initialize();PhysicalCollection(path).initialize()
    gid=db.create_game("First", "PS2")
    other=db.create_game("Unrelated", "GBA")
    messages=[]
    monkeypatch.setattr(QMessageBox,"question",lambda *a,**k:QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox,"warning",lambda *a,**k:messages.append(a[2]) or QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QInputDialog,"getText",lambda *a,**k:("Renamed",True))
    with AcquisitionSession(layout=layout,destination=None,releases=(),access_rules=(),
            artwork_resolver=ArtworkResolver([],lambda *a,**k:b""),may_use_artwork=lambda _:False,
            max_download_bytes=4096,max_extracted_bytes=4096,auto_artwork=False) as session:
        window=MainWindow(application_acquisition_session=session)
        panel=window.application_library_view.connected_panel
        window.show()
        try:
            assert panel.open_title_review()
            editor=panel._title_review_window
            assert panel.open_artwork_review()
            unaffected=panel.grid.tree.topLevelItem(1)
            unrelated_editor=editor.tree.topLevelItem(1)
            def no_full(*a,**k): raise AssertionError("Single-game edit performed a full refresh")
            with monkeypatch.context() as patch:
                patch.setattr(panel,"refresh",no_full)
                patch.setattr(editor,"refresh",no_full)
                assert panel.manual_controls.rename_game(gid)
                editor.tree.setCurrentItem(editor.tree.topLevelItem(0))
                editor.new_name.setText("Second Rename")
                editor._rename()
                assert not messages,messages
                assert panel.grid.tree.topLevelItem(0).text(0)=="Second Rename"
                assert panel.grid.tree.topLevelItem(1) is unaffected
                assert editor.tree.topLevelItem(1) is unrelated_editor
            assert panel.manual_controls.remove(gid),messages
            assert [g["id"] for g in db.list_games()]==[other]
        finally:
            window.close();app.processEvents()

def test_real_add_multiple_games_and_shared_collection(tmp_path,monkeypatch):
    from game_archive_manager.library.manual_library_controls import AddGamesDialog
    app=QApplication.instance() or QApplication([])
    launch=tmp_path/"portable"; launch.mkdir()
    layout=ApplicationLayout.portable(launch,create=True)
    db=LibraryDatabase(layout.library_database())
    db.initialize()
    DigitalArchive(layout.library_database()).initialize()
    PhysicalCollection(layout.library_database()).initialize()
    db.create_game("Existing","PS2")
    messages=[]
    monkeypatch.setattr(QMessageBox,"question",lambda *a,**k:QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox,"warning",lambda *a,**k:messages.append(a[2]) or QMessageBox.StandardButton.Ok)
    def dialog_entry(dialog):
        assert isinstance(dialog,AddGamesDialog)
        dialog.add_item.click()
        for (_,title,platform,_),name,console in zip(dialog.rows,("One","Two"),("PS2","GBA")):
            title.setText(name)
            platform.setCurrentText(console)
        dialog.collection.setCurrentIndex(dialog.collection.count()-1)
        assert dialog.new_collection.isEnabled()
        dialog.new_collection.setText("New Series")
        return QDialog.DialogCode.Accepted
    monkeypatch.setattr(AddGamesDialog,"exec",dialog_entry)
    with AcquisitionSession(layout=layout,destination=None,releases=(),access_rules=(),
            artwork_resolver=ArtworkResolver([],lambda *a,**k:b""),may_use_artwork=lambda _:False,
            max_download_bytes=4096,max_extracted_bytes=4096) as session:
        window=MainWindow(application_acquisition_session=session)
        panel=window.application_library_view.connected_panel
        window.show()
        try:
            assert panel.open_saved_collections()
            assert panel.open_title_review()
            root=panel.grid.tree.topLevelItem(0)
            assert panel.manual_controls.add_game()
            assert not messages,messages
            assert panel.grid.tree.topLevelItem(0) is root
            assert panel.grid.tree.topLevelItemCount()==3
            assert panel._title_review_window.tree.topLevelItemCount()==3
            assert panel._packages_window.table.topLevelItem(0).childCount()==2
            assert len(panel._manual_storage().operations)==1
        finally:
            window.close()
            app.processEvents()
