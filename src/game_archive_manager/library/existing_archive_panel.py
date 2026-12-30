"""Owner-controlled existing archive review; background inventory and hashing."""
from threading import Event
from PySide6.QtCore import Qt,QThread,Signal
from PySide6.QtWidgets import (QWidget,QVBoxLayout,QHBoxLayout,QLabel,QLineEdit,QPushButton,QComboBox,
    QFileDialog,QTableWidget,QTableWidgetItem,QHeaderView,QAbstractItemView,QMessageBox)
from .existing_archive import discover,associate,remembered,recheck_remembered
from .workspace_tabs import compact_button


class _Job(QThread):
    progress=Signal(object,object)
    def __init__(self,action,parent):
        super().__init__(parent)
        self.action=action
        self.cancelled=Event()
        self.result=None
        self.error=None
    def run(self):
        try:
            self.result=self.action(self.cancelled.is_set,self.progress.emit)
        except Exception as exc:
            self.error=str(exc)


class ExistingArchivePanel(QWidget):
    def __init__(self,session,changed,parent=None):
        super().__init__(parent)
        self.session,self.changed=session,changed
        self._job=None
        self._discovery=None
        self._saved=None
        self._rows=()
        self._mode="scan"
        outer=QVBoxLayout(self)
        info=QLabel("Select one console and archive folder. Files are never moved, run or deleted. Filename matches are suggestions; verify only a complete game or a confirmed compilation.")
        info.setWordWrap(True)
        outer.addWidget(info)
        top=QHBoxLayout()
        self.console=QComboBox()
        self.console.addItems(sorted({v["platform"] for g in session.adapter.load() for v in g["versions"]}))
        self.folder=QLineEdit();self.folder.setReadOnly(True);self.folder.setPlaceholderText("Select existing archive folder")
        self.choose=compact_button(QPushButton("Choose Folder..."))
        self.scan=compact_button(QPushButton("Discover Files"))
        self.saved=compact_button(QPushButton("Saved Locations"))
        self.stop=compact_button(QPushButton("Cancel"))
        for w in (self.console,self.choose,self.folder,self.scan,self.saved,self.stop):top.addWidget(w,1 if w is self.folder else 0)
        outer.addLayout(top)
        self.search=QLineEdit();self.search.setPlaceholderText("Filter observed paths or names")
        outer.addWidget(self.search)
        self.table=QTableWidget(0,4)
        self.table.setHorizontalHeaderLabels(("File / recorded path","Match / game","Bytes","Review"))
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0,QHeaderView.ResizeMode.Stretch)
        outer.addWidget(self.table,1)
        self.target_search=QLineEdit();self.target_search.setPlaceholderText("Search other same-console titles (optional)")
        self.target=QComboBox()
        row=QHBoxLayout();row.addWidget(self.target_search,1);row.addWidget(self.target,2)
        outer.addLayout(row)
        self.reason=QLineEdit();self.reason.setPlaceholderText("Reason this file is the complete selected game")
        self.expected=QLineEdit();self.expected.setPlaceholderText("Independent SHA-256 (optional)")
        row=QHBoxLayout();row.addWidget(self.reason,2);row.addWidget(self.expected,1)
        outer.addLayout(row)
        self.link=compact_button(QPushButton("Verify & Link Selected"))
        self.recheck=compact_button(QPushButton("Recheck Saved File"))
        row=QHBoxLayout();row.addStretch();row.addWidget(self.link);row.addWidget(self.recheck)
        outer.addLayout(row)
        self.status=QLabel("Choose a folder or review saved locations. No background scans.")
        self.status.setWordWrap(True);self.status.setTextFormat(Qt.TextFormat.PlainText)
        outer.addWidget(self.status)
        self.choose.clicked.connect(self._choose)
        self.scan.clicked.connect(self._scan)
        self.saved.clicked.connect(self._load_saved)
        self.stop.clicked.connect(self._cancel)
        self.link.clicked.connect(self._link)
        self.recheck.clicked.connect(self._recheck)
        self.search.textChanged.connect(self._render)
        self.console.currentTextChanged.connect(self._invalidate)
        self.table.itemSelectionChanged.connect(self._targets)
        self.target_search.textChanged.connect(self._targets)
        self.target.currentIndexChanged.connect(self._controls)
        self.reason.textChanged.connect(self._controls)
        self._controls()

    def _controls(self,*_):
        busy=self._job is not None
        for w in (self.choose,self.console,self.saved,self.search,self.table):
            w.setEnabled(not busy)
        self.scan.setEnabled(not busy and bool(self.folder.text()) and bool(self.console.currentText()))
        self.stop.setEnabled(busy)
        scan=self._mode=="scan" and self._discovery is not None and self._discovery.review is not None
        for w in (self.target_search,self.target,self.reason,self.expected):
            w.setEnabled(not busy and scan)
        self.link.setEnabled(not busy and scan and self._selected() is not None and self.target.currentData() is not None and bool(self.reason.text().strip()))
        self.recheck.setEnabled(not busy and self._mode=="saved" and self._selected() is not None)

    def _choose(self):
        folder=QFileDialog.getExistingDirectory(self,"Choose existing archive folder")
        if folder:
            from pathlib import Path
            self.folder.setText(str(Path(folder)))
            self._invalidate()

    def _invalidate(self,*_):
        self._mode="scan";self._discovery=None;self._saved=None
        self._render()
        self._controls()

    def _begin(self,kind,action):
        if self._job is not None:return
        self._job=_Job(action,self)
        self._job.kind=kind
        self._job.finished.connect(self._finished)
        self._job.progress.connect(self._progress)
        self._controls()
        self._job.start()

    def _scan(self):
        if self._job is not None:return
        folder,platform=self.folder.text(),self.console.currentText()
        self._invalidate()
        self.status.setText("Inspecting selected folder metadata only...")
        self._begin("scan",lambda cancel,progress:discover(self.session,folder,platform,confirmed=True,cancelled=cancel))

    def _load_saved(self):
        if self._job is not None:return
        try:
            self._saved=remembered(self.session.digital)
            self._mode="saved"
            self._render()
            self.status.setText("Historical saved paths. Recheck one file to resolve the current drive letter and verify its hash. Offline files keep their historical status.")
        except (OSError,ValueError,RuntimeError) as exc:
            self.status.setText("Registry unavailable: "+str(exc))

    def _render(self,*_):
        query=self.search.text().casefold()
        rows=[]
        if self._mode=="saved":
            for row in self._saved or ():
                cells=(row["file_path"],row["title"],str(row["size_bytes"]),"Saved / not rechecked")
                if query in " ".join(cells).casefold():rows.append((row,cells))
        elif self._discovery is not None:
            if self._discovery.review:
                for item in self._discovery.review.items:
                    m=item.match
                    cells=(m.archive.observed_path,", ".join(s.target.title for s in m.suggestions) or "No match",str(m.archive.size_bytes),m.status)
                    if query in " ".join(cells).casefold():rows.append((m,cells))
            else:
                for item in self._discovery.inventory.candidates:
                    cells=(item.observed_path,"Incomplete scan",str(item.size_bytes),"Rescan required")
                    if query in " ".join(cells).casefold():rows.append((item,cells))
        self._rows=tuple(row for row,_ in rows)
        self.table.blockSignals(True)
        self.table.clearSelection();self.table.setRowCount(len(rows))
        for i,(_,cells) in enumerate(rows):
            for j,value in enumerate(cells):
                self.table.setItem(i,j,QTableWidgetItem(value))
        self.table.blockSignals(False)
        self._targets()

    def _selected(self):
        rows=self.table.selectionModel().selectedRows()
        return self._rows[rows[0].row()] if rows and rows[0].row()<len(self._rows) else None

    def _targets(self,*_):
        prior=self.target.currentData()
        self.target.blockSignals(True);self.target.clear()
        self.target.addItem("Select exact target",None)
        row=self._selected()
        if self._mode=="scan" and self._discovery and self._discovery.review and row is not None:
            query=self.target_search.text().casefold().strip()
            targets=([t for t in self._discovery.review.manual_targets if query in (t.title+" "+t.edition).casefold()]
                     if query else [s.target for s in row.suggestions])
            for t in targets:
                self.target.addItem(f"{t.title} ({t.platform}{' / '+t.edition if t.edition else ''}) [{t.kind}]",t)
                if t==prior:self.target.setCurrentIndex(self.target.count()-1)
        self.target.blockSignals(False)
        self._controls()

    def _link(self):
        match,target=self._selected(),self.target.currentData()
        if self._job is not None or match is None or target is None:return
        reason,expected=self.reason.text(),self.expected.text().strip()
        if QMessageBox.question(self,"Confirm complete archive","Link this file to the selected exact game or confirmed package? "
            "A hash check verifies recorded bytes, not game identity unless an independent digest is available. No archive file is modified.",
            QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:return
        discovery=self._discovery
        self.status.setText("Reading selected file for SHA-256 verification...")
        self._begin("link",lambda cancel,progress:associate(self.session,discovery,match.archive,target,reason=reason,
            expected_sha256=expected,confirmed=True,cancelled=cancel,progress=progress))

    def _recheck(self):
        row=self._selected()
        if self._job is not None or row is None or self._mode!="saved":return
        self.status.setText("Rechecking the selected remembered physical file...")
        self._begin("recheck",lambda cancel,progress:recheck_remembered(self.session,row,confirmed=True,cancelled=cancel,progress=progress))

    def _progress(self,done,total):
        self.status.setText(f"Verifying selected file: {min(100,int(100*done/total))}%")

    def _cancel(self):
        if self._job:
            self._job.cancelled.set()
            self.status.setText("Stopping safely...")

    def _finished(self):
        job,self._job=self._job,None
        if job is None:return
        if job.error:
            self.status.setText("Operation refused: "+job.error)
        elif job.kind=="scan":
            self._discovery=job.result;self._render()
            inventory=job.result.inventory
            if inventory.reviewable:
                self.status.setText(f"{len(inventory.candidates)} candidate files. Select one and review the exact target.")
            else:
                self.status.setText("Incomplete scan; linking disabled. "+("; ".join(i.reason for i in inventory.issues)))
        else:
            try:
                self.changed()
                self._load_saved()
                self.status.setText("Verified and saved. No archive file was changed.")
            except Exception as exc:
                self.status.setText("Verified and saved; refresh library manually: "+str(exc))
        job.deleteLater()
        self._controls()

    def closeEvent(self,event):
        if self._job is not None:
            self._cancel();event.ignore();return
        super().closeEvent(event)
