"""Small production controls for explicitly reviewed manual library changes."""
from contextlib import closing
import sqlite3

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (QComboBox,QDialog,QDialogButtonBox,QFormLayout,
    QInputDialog,QLineEdit,QMenu,QMessageBox,QPushButton,QVBoxLayout,QHBoxLayout,
    QWidget,QScrollArea,QLabel)
from .console_aliases import supported_consoles
from .manual_library import (preview_manual_edit,execute_manual_edit,
    preview_manual_batch,execute_manual_batch)
from .record_deletion import preview_record_deletion, execute_record_deletion
from .user_collections import list_collections, memberships
from .workspace_tabs import compact_button

_ERRORS=(ValueError,RuntimeError,PermissionError,OSError,sqlite3.Error)

class AddGamesDialog(QDialog):
    def __init__(self,parent,collections):
        super().__init__(parent)
        self.setWindowTitle("Add Game")
        self.resize(680,320)
        root=QVBoxLayout(self)
        root.addWidget(QLabel("Add individual games; a collection is optional."))
        self.rows=[]
        scroll=QScrollArea(self)
        scroll.setWidgetResizable(True)
        body=QWidget(scroll)
        self.items=QVBoxLayout(body)
        self.items.addStretch()
        scroll.setWidget(body)
        root.addWidget(scroll,1)
        controls=QHBoxLayout()
        self.add_item=QPushButton("Add Item",self)
        self.remove_item=QPushButton("Remove Last Item",self)
        controls.addWidget(self.add_item)
        controls.addWidget(self.remove_item)
        controls.addStretch()
        root.addLayout(controls)
        form=QFormLayout()
        self.collection=QComboBox(self)
        self.collection.addItem("No collection",None)
        for cid,name in collections:
            self.collection.addItem(name,cid)
        self.collection.addItem("Create new collection...", "")
        self.new_collection=QLineEdit(self)
        self.new_collection.setPlaceholderText("New collection name")
        self.new_collection.setEnabled(False)
        self.collection.currentIndexChanged.connect(
            lambda *_:self.new_collection.setEnabled(self.collection.currentData()==""))
        form.addRow("Collection:",self.collection)
        form.addRow("New collection:",self.new_collection)
        root.addLayout(form)
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel,self)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        self.add_item.clicked.connect(self.append_item)
        self.remove_item.clicked.connect(self.remove_last)
        self.append_item()

    def append_item(self):
        if len(self.rows)>=50:
            return
        item=QWidget(self)
        layout=QHBoxLayout(item)
        layout.setContentsMargins(0,0,0,0)
        title=QLineEdit(item)
        title.setPlaceholderText("Game title")
        title.setAccessibleName("Game title")
        platform=QComboBox(item)
        platform.setEditable(True)
        platform.setAccessibleName("Console")
        platform.addItem("")
        platform.addItems(supported_consoles())
        edition=QLineEdit(item)
        edition.setPlaceholderText("Edition (optional)")
        layout.addWidget(title,3)
        layout.addWidget(platform,2)
        layout.addWidget(edition,2)
        self.items.insertWidget(self.items.count()-1,item)
        self.rows.append((item,title,platform,edition))
        self.remove_item.setEnabled(len(self.rows)>1)
        self.add_item.setEnabled(len(self.rows)<50)
        title.setFocus()

    def remove_last(self):
        if len(self.rows)>1:
            item,*_=self.rows.pop()
            self.items.removeWidget(item)
            item.deleteLater()
        self.remove_item.setEnabled(len(self.rows)>1)
        self.add_item.setEnabled(True)

    def values(self):
        games=[dict(title=title.text(),platform=platform.currentText(),edition=edition.text())
               for _,title,platform,edition in self.rows]
        selected=self.collection.currentData()
        name=self.new_collection.text() if selected=="" else ""
        if selected=="" and not name.strip():
            raise ValueError("Enter a new collection name")
        return games, selected or "", name


class ManualLibraryControls:
    def __init__(self,parent,database,storage,on_changed):
        self.parent=parent
        self.database=database
        self.storage=storage
        self.on_changed=on_changed
        self.add_button=QPushButton("Add Game...",parent)
        self.add_button.setObjectName("addManualGame")
        compact_button(self.add_button)
        self.add_button.clicked.connect(self.add_game)

    def _read(self,gid):
        path=self.database()
        if path is None:
            raise ValueError("Open the application library first")
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            title=db.execute("SELECT title FROM games WHERE id=?",(gid,)).fetchone()
            if title is None:
                raise ValueError("Selected game no longer exists")
            versions=tuple(db.execute("SELECT id,platform,edition,is_preferred FROM game_versions WHERE game_id=? ORDER BY platform COLLATE NOCASE,edition,id",(gid,)))
            current={cid for game,cid,_ in memberships(db) if game==gid}
            collections=list_collections(db)
            return title[0],versions,collections,current

    def _form(self,title,*,include_title):
        dialog=QDialog(self.parent)
        dialog.setWindowTitle(title)
        layout=QFormLayout(dialog)
        if include_title:
            game=QLineEdit(dialog)
            layout.addRow("Game title:",game)
        platform=QComboBox(dialog)
        platform.setEditable(True)
        platform.addItem("")
        platform.addItems(supported_consoles())
        layout.addRow("Console:",platform)
        edition=QLineEdit(dialog)
        edition.setPlaceholderText("Optional")
        layout.addRow("Edition:",edition)
        buttons=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel,dialog)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addRow(buttons)
        if dialog.exec()!=QDialog.DialogCode.Accepted:
            return None
        values={"platform":platform.currentText(),"edition":edition.text()}
        if include_title: values["title"]=game.text()
        return values

    def _confirm(self,title,text):
        return QMessageBox.question(self.parent,title,text,
            QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)==QMessageBox.StandardButton.Yes

    def _changed(self,gid):
        try:
            self.on_changed(gid)
        except _ERRORS as exc:
            QMessageBox.warning(self.parent,"Saved; reload library",str(exc))

    def run(self,operation,**kwargs):
        try:
            storage=self.storage()
            plan=preview_manual_edit(storage,operation,**kwargs)
            if not plan.changed:
                QMessageBox.information(self.parent,"No changes needed",plan.description+" is already recorded.")
                return False
            if not self._confirm("Confirm library change",plan.description+"\n\nA verified backup will be retained. No game files will change."):
                return False
            result=execute_manual_edit(storage,plan,confirmed=True)
        except _ERRORS as exc:
            QMessageBox.warning(self.parent,"Library change refused",str(exc))
            return False
        if result.changed:
            self._changed(result.game_id)
        return result.changed

    def add_game(self):
        try:
            path=self.database()
            if path is None:
                raise ValueError("Open the application library first")
            with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as db:
                db.execute("PRAGMA query_only=ON")
                collections=list_collections(db)
            dialog=AddGamesDialog(self.parent,collections)
            if dialog.exec()!=QDialog.DialogCode.Accepted:
                return False
            games,cid,name=dialog.values()
            storage=self.storage()
            plan=preview_manual_batch(storage,games,collection_id=cid,collection_name=name)
            if not self._confirm("Confirm library addition",plan.description+"\n\nA verified backup will be retained. No game files will change."):
                return False
            ids=execute_manual_batch(storage,plan,confirmed=True)
        except _ERRORS as exc:
            QMessageBox.warning(self.parent,"Library addition refused",str(exc))
            return False
        self._changed(ids[0] if len(ids)==1 else ids)
        return True

    def add_version(self,gid):
        values=self._form("Add Console Version",include_title=False)
        return self.run("add_version",game_id=gid,**values) if values is not None else False

    def rename_game(self,gid):
        from .editor_rename import LibraryTitleEditor
        try:
            title,_,_,_=self._read(gid)
            name,ok=QInputDialog.getText(self.parent,"Rename Game","Game title:",text=title)
            if not ok:
                return False
            storage=self.storage()
            editor=LibraryTitleEditor(storage.database,storage.backups,development_mode=True,storage_context=storage)
            plan=editor.preview_rename(gid,name,remember_old_title=True)
            if not plan.change_needed:
                return False
            if not self._confirm("Confirm Game Rename",f"Rename {plan.old_title} to {plan.new_title}?\nThe previous title is retained as a source alias. Game files and existing versions are preserved."):
                return False
            result=editor.rename_game(gid,plan.new_title,confirmed=True,remember_old_title=True,
                                     expected_old_title=plan.old_title,expected_state=plan.state_token)
        except _ERRORS as exc:
            QMessageBox.warning(self.parent,"Rename refused",str(exc))
            return False
        if result.changed:
            self._changed(gid)
        return result.changed

    def create_collection(self,gid):
        name,ok=QInputDialog.getText(self.parent,"New Personal Collection","Collection name:")
        return self.run("create_collection",game_id=gid,collection_name=name) if ok else False

    def remove(self,gid,vid=None):
        try:
            storage=self.storage()
            title,versions,_,_=self._read(gid)
            replacement=None
            if vid is not None:
                target=next((v for v in versions if v[0]==vid),None)
                if target is None: raise ValueError("Selected version no longer exists")
                if len(versions)==1:
                    raise ValueError("This is the last console version. Use Remove Game instead.")
                if target[3]:
                    options=[v for v in versions if v[0]!=vid]
                    labels=[f"{v[1]} {v[2]} [{v[0]}]" for v in options]
                    label,ok=QInputDialog.getItem(self.parent,"Choose Replacement","Preferred console after removal:",labels,0,False)
                    if not ok: return False
                    replacement=options[labels.index(label)][0]
            plan=preview_record_deletion(storage.database,gid,version_id=vid,replacement_preferred_version_id=replacement, application_policy=True, archive_policy=True)
            if not plan.eligible_for_further_review:
                raise ValueError("\n".join(b.message for b in plan.blockers))
            desc=f"Remove {'the selected console version of' if vid else 'all catalog records for'} {title}?"
            if plan.detached_memberships:
                desc+=f"\n\nUnassign from {len(plan.detached_memberships)} personal collection(s). Collections themselves remain intact."
            if plan.detached_import_history:
                desc+="\n\nRemove associated catalog, title aliases and verification records from the active library. The original file paths, verification and import evidence will be retained in the recovery backup; the spreadsheet can be imported again."
                holdings=dict(plan.detached_import_history).get("physical_copies", ())
                if holdings:
                    desc+=f"\n\nRemove {sum(r[2] for r in holdings)} recorded physical copies from this catalog only. The physical games are unaffected; exact owners and quantities remain recoverable."
            if not self._confirm("Confirm record removal",desc+"\n\nNo game files will be deleted. Pending artwork retrieval for removed versions will be cancelled. Active retrieval and shared or unfinished acquisitions require review. Completed independent acquisition history is retained. Artwork images and assignment history will be retained, along with a validated backup and recovery audit."):
                return False
            result=execute_record_deletion(storage.database,storage.backups,plan,confirmed=True,
                                           development_mode=True,storage_context=storage)
        except _ERRORS as exc:
            QMessageBox.warning(self.parent,"Record removal refused",str(exc))
            return False
        self._changed(result.game_id)
        return True

    def menu(self,gid,vid=None,*,dispatch=None):
        _,versions,collections,current=self._read(gid)
        menu=QMenu(self.parent)
        def action(parent,label,callback,name=None,enabled=True):
            a=parent.addAction(label)
            if name: a.setObjectName(name)
            a.setEnabled(enabled)
            a.triggered.connect(lambda _checked=False:callback() if dispatch is None else dispatch(callback))
            return a
        action(menu,"Add Game...",self.add_game,"contextAddGame")
        action(menu,"Add Console Version...",lambda:self.add_version(gid),"contextAddVersion")
        action(menu,"Rename Game...",lambda:self.rename_game(gid),"contextRenameGame")
        if vid is not None:
            version=next((v for v in versions if v[0]==vid),None)
            if version is None: raise ValueError("Selected version no longer exists")
            action(menu,"Set as Preferred Console",lambda:self.run("set_preferred",game_id=gid,version_id=vid),
                   "contextSetPreferred",not bool(version[3]))
        else:
            preferred=menu.addMenu("Preferred Console")
            for version_id,platform,edition,is_preferred in versions:
                action(preferred,platform+(" - "+edition if edition else "")+(" (current)" if is_preferred else ""),
                       lambda v=version_id:self.run("set_preferred",game_id=gid,version_id=v),
                       "contextSetPreferred",not bool(is_preferred))
        groups=menu.addMenu("Personal Collections")
        action(groups,"New Collection...",lambda:self.create_collection(gid),"contextNewCollection")
        for cid,name in collections:
            action(groups,("Remove from " if cid in current else "Add to ")+name,
                   lambda c=cid,op="remove_from_collection" if cid in current else "add_to_collection":
                     self.run(op,game_id=gid,collection_id=c),"contextCollectionMembership")
        menu.addSeparator()
        if vid is not None:
            action(menu,"Remove Console Version...",lambda:self.remove(gid,vid),"contextRemoveVersion")
        action(menu,"Remove Game...",lambda:self.remove(gid),"contextRemoveGame")
        return menu

    def attach(self,widget,target):
        widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        def show(point):
            item=widget.itemAt(point)
            if item is None or item.isHidden():
                return
            result=target(item)
            if result is None: return
            widget.setCurrentItem(item)
            try:
                pending=[]
                menu=self.menu(*result,dispatch=pending.append)
                menu.exec(widget.viewport().mapToGlobal(point))
                menu.deleteLater()
                # Never rebuild a view while its native context menu is dispatching.
                if pending:
                    QTimer.singleShot(0,self.parent,pending[0])
            except _ERRORS as exc:
                QMessageBox.warning(self.parent,"Library actions unavailable",str(exc))
        widget.customContextMenuRequested.connect(show)
