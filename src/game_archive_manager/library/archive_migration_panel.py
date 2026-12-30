"""Live, explicitly reviewed migration tab; no source cleanup."""
from pathlib import Path
from threading import Event
from PySide6.QtCore import QThread, Signal, Qt
from PySide6.QtWidgets import (QWidget,QVBoxLayout,QHBoxLayout,QLabel,QLineEdit,QPushButton,
    QFileDialog,QTableWidget,QTableWidgetItem,QHeaderView,QAbstractItemView,QCheckBox,
    QMessageBox,QPlainTextEdit)
from .archive_migration import preview,migrate
from .workspace_tabs import compact_button


class _Job(QThread):
    progress=Signal(str)
    def __init__(self,operation,parent):
        super().__init__(parent)
        self.operation=operation
        self.cancelled=Event()
        self.result=None
        self.error=None
    def run(self):
        try:self.result=self.operation(self.cancelled.is_set,self.progress.emit)
        except Exception as exc:self.error=str(exc)


class ArchiveMigrationPanel(QWidget):
    def __init__(self,session,on_changed,parent=None):
        super().__init__(parent)
        self.session=session
        self.on_changed=on_changed
        self._job=None
        self._preview=None
        self._mode=""
        outer=QVBoxLayout(self)
        heading=QLabel("Move Game Collection ? verified copy and library path update")
        heading.setWordWrap(True);outer.addWidget(heading)
        notice=QLabel("Select the existing source and replacement folders. Registered single-file and directory-manifest archives are eligible. "
                      "The original files are retained; no file is overwritten or deleted.")
        notice.setWordWrap(True);outer.addWidget(notice)
        self.source=QLineEdit();self.source.setReadOnly(True);self.source.setPlaceholderText("Current archive folder")
        self.target=QLineEdit();self.target.setReadOnly(True);self.target.setPlaceholderText("Replacement archive folder")
        self.choose_source=compact_button(QPushButton("Source..."))
        self.choose_target=compact_button(QPushButton("Destination..."))
        self.scan=compact_button(QPushButton("Review"))
        self.health=compact_button(QPushButton("Inspect Storage"))
        for button,field in ((self.choose_source,self.source),(self.choose_target,self.target)):
            row=QHBoxLayout();row.addWidget(button);row.addWidget(field,1);outer.addLayout(row)
            button.clicked.connect(lambda checked=False,f=field:self._choose(f))
        row=QHBoxLayout()
        self.search=QLineEdit();self.search.setPlaceholderText("Search games or files")
        row.addWidget(self.scan);row.addWidget(self.health);row.addWidget(self.search,1);outer.addLayout(row)
        self.table=QTableWidget(0,5)
        self.table.setHorizontalHeaderLabels(("Copy","Game(s)","Source file","Bytes","Review"))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(1,QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(2,QHeaderView.ResizeMode.Stretch)
        outer.addWidget(self.table,1)
        row=QHBoxLayout()
        self.select_all=compact_button(QPushButton("Select Eligible"))
        self.clear=compact_button(QPushButton("Clear"))
        self.retry=QCheckBox("Reuse matching destination members on retry")
        self.start=compact_button(QPushButton("Copy & Update Library"))
        self.cancel=compact_button(QPushButton("Stop"))
        for w in (self.select_all,self.clear,self.retry,self.start,self.cancel):row.addWidget(w)
        row.addStretch(1);outer.addLayout(row)
        self.status=QLabel();self.status.setWordWrap(True);self.status.setTextFormat(Qt.TextFormat.PlainText);outer.addWidget(self.status)
        self.log=QPlainTextEdit();self.log.setReadOnly(True);self.log.setMaximumHeight(120);outer.addWidget(self.log)
        self.scan.clicked.connect(self._review)
        self.health.clicked.connect(self._health)
        self.search.textChanged.connect(self._filter)
        self.table.itemChanged.connect(self._controls)
        self.select_all.clicked.connect(lambda:self._select(True))
        self.clear.clicked.connect(lambda:self._select(False))
        self.retry.toggled.connect(self._controls)
        self.start.clicked.connect(self._start)
        self.cancel.clicked.connect(self._stop)
        self._controls()
    def _choose(self,field):
        selected=QFileDialog.getExistingDirectory(self,"Select archive folder")
        if selected:
            field.setText(str(Path(selected)));self._preview=None;self.table.setRowCount(0);self._controls()
    def _selected(self):
        if self._preview is None:return []
        return [item for i,item in enumerate(self._preview[3])
                if not item.reason and self.table.item(i,0) is not None
                and self.table.item(i,0).checkState()==Qt.CheckState.Checked]
    def _controls(self,*args):
        busy=self._job is not None
        selected=self._selected()
        self.choose_source.setEnabled(not busy);self.choose_target.setEnabled(not busy)
        self.scan.setEnabled(not busy and bool(self.source.text() and self.target.text()))
        self.health.setEnabled(not busy and bool(self.source.text() or self.target.text()))
        for w in (self.table,self.select_all,self.clear,self.retry):w.setEnabled(not busy and self._preview is not None)
        self.cancel.setEnabled(busy)
        self.start.setEnabled(not busy and bool(selected))
        if not busy and self._preview:
            total=sum(item.size for item in selected)
            self.status.setText(f"{len(selected)} selected archives ? {total:,} bytes ? {self._preview[2]:,} bytes free at review. "
                                "Existing originals are kept.")
    def _launch(self,mode,operation):
        self._mode=mode;self._job=_Job(operation,self)
        self._job.progress.connect(self.status.setText)
        self._job.finished.connect(self._finished)
        self._controls();self._job.start()
    def _review(self):
        if self._job:return
        self._preview=None;self.table.setRowCount(0)
        source,target=self.source.text(),self.target.text()
        self._launch("review",lambda cancelled,progress:preview(self.session,source,target))
        self.status.setText("Reviewing registered archives and destination capacity...")
    def _health(self):
        if self._job:return
        from .drive_health import observe
        folders=tuple(dict.fromkeys(f.text() for f in (self.source,self.target) if f.text()))
        def work(cancelled,progress):
            results=[]
            for folder in folders:
                if cancelled():break
                progress("Reading selected storage status...")
                try:
                    info=observe(folder,confirmed=True)
                    results.append(f"{info.path} | {info.label} | {info.filesystem} | GUID {info.volume_id}\\n"
                                   f"{info.free:,} / {info.capacity:,} bytes free | Disk {info.disk} / {info.bus} | "
                                   f"Health: {info.health}; Operational: {info.operational}\\n{info.limitation}")
                except Exception as exc:results.append(folder+": "+str(exc))
            return results
        self._launch("health",work)
    def _render(self):
        self.table.blockSignals(True)
        try:
            items=self._preview[3] if self._preview else ()
            self.table.setRowCount(len(items))
            for i,item in enumerate(items):
                check=QTableWidgetItem()
                check.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable if not item.reason
                               else Qt.ItemFlag.NoItemFlags)
                check.setCheckState(Qt.CheckState.Unchecked)
                self.table.setItem(i,0,check)
                for j,value in enumerate((item.titles,item.path,str(item.size),item.reason or "Eligible"),1):
                    self.table.setItem(i,j,QTableWidgetItem(value))
        finally:self.table.blockSignals(False)
        self._filter()
    def _filter(self,*args):
        word=self.search.text().casefold()
        if self._preview:
            for i,item in enumerate(self._preview[3]):
                self.table.setRowHidden(i,word not in (item.titles+" "+item.path).casefold())
    def _select(self,enabled):
        if not self._preview:return
        self.table.blockSignals(True)
        try:
            for i,item in enumerate(self._preview[3]):
                if not item.reason:
                    self.table.item(i,0).setCheckState(Qt.CheckState.Checked if enabled and not self.table.isRowHidden(i) else Qt.CheckState.Unchecked)
        finally:self.table.blockSignals(False)
        self._controls()
    def _start(self):
        items=tuple(self._selected())
        if not items or self._job:return
        if len({item.name.casefold() for item in items})!=len(items):
            self.log.appendPlainText("Selected filenames collide in the replacement folder. Review separate groups.")
            return
        source,target,free,_=self._preview
        if sum(i.size for i in items)>free and not self.retry.isChecked():
            self.log.appendPlainText("Selected files exceed available capacity at review.")
            return
        if QMessageBox.question(self,"Approve archive migration",
                f"Copy and verify {len(items)} archives to {target.path}? Update library paths only after verification. Originals remain untouched.",
                QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:return
        retry=self.retry.isChecked()
        def work(cancelled,progress):
            results=[]
            for item in items:
                if cancelled():break
                try:
                    path=migrate(self.session,source,target,item,confirmed=True,retry=retry,cancelled=cancelled,
                                 progress=lambda done,total:progress(f"{item.name}: {done:,} / {total:,} bytes"))
                    results.append((item.name,"Verified and registered: "+path))
                except Exception as exc:results.append((item.name,"Not registered: "+str(exc)))
            return results
        self._launch("copy",work)
    def _stop(self):
        if self._job:self._job.cancelled.set();self.status.setText("Stopping safely; completed copies remain registered.")
    def _finished(self):
        job,self._job=self._job,None
        if not job:return
        if job.error:self.log.appendPlainText(job.error)
        elif self._mode=="review":
            self._preview=job.result;self._render()
        elif self._mode=="health":
            for result in job.result:self.log.appendPlainText(result)
            self.status.setText("Read-only storage inspection finished.")
        else:
            for name,result in job.result:self.log.appendPlainText(name+" ? "+result)
            self._preview=None;self.table.setRowCount(0)
            try:self.on_changed()
            except Exception as exc:self.log.appendPlainText("Library refresh failed: "+str(exc))
            self.status.setText("Copy batch finished. Review again for remaining files. Originals preserved.")
        job.deleteLater();self._controls()
    def closeEvent(self,event):
        if self._job:self._stop();event.ignore();return
        super().closeEvent(event)
