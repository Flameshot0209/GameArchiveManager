"""Asynchronous tool inventory and explicit managed copies in the GAM workspace."""
from threading import Event

from PySide6.QtCore import QThread, Qt, Signal
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
                               QPushButton, QFileDialog, QTableWidget, QTableWidgetItem,
                               QHeaderView, QAbstractItemView, QMessageBox, QPlainTextEdit)
from ..core.tool_discovery_record import read_record, save_record
from .tool_discovery import discover_tools
from .managed_tools import review_tool,copy_tool,list_managed
from .workspace_tabs import compact_button


class _DiscoveryJob(QThread):
    def __init__(self, directory, layout_id, parent):
        super().__init__(parent)
        self.directory, self.layout_id = directory, layout_id
        self.cancelled = Event()
        self.record = None
        self.error = None

    def run(self):
        try:
            self.record = discover_tools(self.directory, self.layout_id, confirmed=True,
                                         cancelled=self.cancelled.is_set)
        except (OSError, ValueError, TypeError, RuntimeError) as error:
            self.error = str(error)


class _ManagedJob(QThread):
    progress=Signal(str)
    def __init__(self,operation,mode,parent):
        super().__init__(parent)
        self.operation=operation
        self.mode=mode
        self.cancelled=Event()
        self.result=None
        self.error=None
    def run(self):
        try:self.result=self.operation(self.cancelled.is_set,self.progress.emit)
        except Exception as exc:self.error=str(exc)


class ToolDiscoveryPanel(QWidget):
    def __init__(self, layout, parent=None):
        super().__init__(parent)
        self.layout_state = layout
        self._job = None
        self._record, self._expected = read_record(layout)
        self._dirty = False
        outer = QVBoxLayout(self)
        notice = QLabel("Choose a folder containing existing BIOS, console setup, converters or scripts. "
                        "Discovery reads metadata only. Selected tools can be separately reviewed and copied into GAM storage; originals are retained and never executed.")
        notice.setWordWrap(True)
        notice.setTextFormat(Qt.TextFormat.PlainText)
        outer.addWidget(notice)
        row = QHBoxLayout()
        self.directory = QLineEdit(self._record["directory"] if self._record else "")
        self.directory.setReadOnly(True)
        self.directory.setPlaceholderText("Select a folder")
        self.choose = compact_button(QPushButton("Choose Folder..."))
        self.scan = compact_button(QPushButton("Discover Tools"))
        self.cancel = compact_button(QPushButton("Cancel Scan"))
        self.save = compact_button(QPushButton("Save Inventory"))
        self.copy = compact_button(QPushButton("Review Managed Copy..."))
        for widget in (self.choose, self.scan, self.cancel, self.save, self.copy):
            row.addWidget(widget)
        row.addWidget(self.directory, 1)
        outer.addLayout(row)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search discovered tools...")
        outer.addWidget(self.search)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(("File path (as observed)", "Category", "Bytes"))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        outer.addWidget(self.table, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        outer.addWidget(self.status)
        self.managed=QPlainTextEdit()
        self.managed.setReadOnly(True)
        self.managed.setMaximumHeight(110)
        outer.addWidget(self.managed)
        self.copy.clicked.connect(self._review_copy)
        self.table.itemSelectionChanged.connect(self._controls)
        self.choose.clicked.connect(self._choose)
        self.scan.clicked.connect(self._start)
        self.cancel.clicked.connect(self._cancel)
        self.save.clicked.connect(self._save)
        self.search.textChanged.connect(self._render)
        self._render()
        self._controls()
        self._managed_list()
        if self._record:
            self.status.setText("Saved historical inventory; paths have not been rechecked.")
        else:
            self.status.setText("No inventory. Discovery runs only when requested.")

    def _controls(self):
        busy = self._job is not None
        self.choose.setEnabled(not busy)
        self.scan.setEnabled(not busy and bool(self.directory.text()))
        self.cancel.setEnabled(busy)
        self.save.setEnabled(not busy and self._dirty and self._record is not None)
        self.copy.setEnabled(not busy and self._record is not None and self._record["complete"] and self._selected() is not None)
        self.table.setEnabled(not busy)

    def _choose(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose tool discovery folder")
        if folder:
            from pathlib import Path
            selected = str(Path(folder))
            if selected != self.directory.text():
                self.directory.setText(selected)
                self._record = None
                self._dirty = False
                self._render()
                self.status.setText("Selected folder. Choose Discover Tools to review its metadata.")
            self._controls()

    def _start(self):
        if self._job is not None or not self.directory.text():
            return
        self._job = _DiscoveryJob(self.directory.text(), self.layout_state.layout_id, self)
        self._job.finished.connect(self._finished)
        self.status.setText("Inspecting the selected folder. Other tabs remain available.")
        self._controls()
        self._job.start()

    def _cancel(self):
        if self._job is not None:
            self._job.cancelled.set()
            self.status.setText("Stopping after the current metadata operation.")

    def _finished(self):
        job = self._job
        if job is None:
            return
        # finished is emitted before final native thread cleanup. Join before
        # releasing the wrapper or starting a second worker.
        job.wait()
        if isinstance(job,_ManagedJob):
            try:
                self._managed_finished(job)
            finally:
                if self._job is job:
                    self._job = None
                job.deleteLater()
                self._controls()
            return
        self._job = None
        if job.error:
            self.status.setText("Discovery refused: " + job.error)
        elif job.record is not None:
            self._record = job.record
            self._dirty = True
            self._render()
            message = f"{len(job.record['tools'])} candidate tools; {job.record['entries_seen']} entries inspected."
            if not job.record["complete"]:
                message += " Partial inventory: " + job.record["issues"][0]["reason"]
            self.status.setText(message + " Review before saving. No file content was read.")
        job.deleteLater()
        self._controls()

    def _render(self):
        word = self.search.text().casefold()
        records = self._record["tools"] if self._record else ()
        rows = [row for row in records if word in (row["path"]+" "+row["category"]).casefold()]
        self.table.setRowCount(len(rows))
        for i, row in enumerate(rows):
            for j, value in enumerate((row["path"], row["category"], str(row["size_bytes"]))):
                item=QTableWidgetItem(value)
                if j==0:item.setData(Qt.ItemDataRole.UserRole,row)
                self.table.setItem(i,j,item)
        self._controls()

    def _selected(self):
        rows=self.table.selectionModel().selectedRows()
        if len(rows)!=1:return None
        item=self.table.item(rows[0].row(),0)
        return item.data(Qt.ItemDataRole.UserRole) if item is not None else None

    def _managed_list(self):
        try:
            rows=list_managed(self.layout_state)
            self.managed.setPlainText("Managed copies (not executed):\\n"+"\\n".join(
                f"{rec['category']} ? {payload.name} ? {status}\\n{payload}\\nSHA-256: {rec['sha256']}"
                for rec,payload,status,_,_ in rows) if rows else "No managed copies.")
        except (OSError,ValueError,TypeError) as exc:
            self.managed.setPlainText("Managed inventory unavailable: "+str(exc))

    def _managed_launch(self,operation,mode):
        self._job=_ManagedJob(operation,mode,self)
        self._job.progress.connect(self.status.setText)
        self._job.finished.connect(self._finished)
        self._controls();self._job.start()

    def _review_copy(self):
        selected=self._selected()
        if selected is None or self._job or not self._record or not self._record["complete"]:return
        inventory=self._record
        if QMessageBox.question(self,"Review selected tool",
            f"Read and hash this exact existing file? Nothing will be executed or changed.\\n{selected['path']}",
            QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:return
        self._managed_launch(lambda cancelled,progress:review_tool(self.layout_state,inventory,selected,confirmed=True,
            cancelled=cancelled,progress=lambda done,total:progress(f"Reviewing {done:,} / {total:,} bytes")),"review")
        self.status.setText("Hashing selected tool...")
    def _managed_finished(self,job):
        if job.error:
            self.status.setText("Managed copy refused: "+job.error);self._managed_list();return
        if job.mode=="review":
            if job.cancelled.is_set():
                self.status.setText("Copy review cancelled.")
                return
            review=job.result
            if QMessageBox.question(self,"Approve managed copy",
                f"Store a verified copy of {review.candidate.observed_path}?\\nSHA-256: {review.digest}\\n"
                "Original remains unchanged. This is not approval to execute or redistribute the tool.",
                QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No)==QMessageBox.StandardButton.Yes and not job.cancelled.is_set():
                self._managed_launch(lambda cancelled,progress:copy_tool(self.layout_state,review,confirmed=True,
                    cancelled=cancelled,progress=lambda done,total:progress(f"Copying {done:,} / {total:,} bytes")),"copy")
            else:self.status.setText("Copy not approved.")
        else:
            self.status.setText("Verified managed copy: "+job.result)
            self._managed_list()

    def _save(self):
        if self._job is not None or not self._dirty:
            return
        try:
            self._expected = save_record(self.layout_state, self._record, self._expected, confirmed=True)
        except (OSError, ValueError, TypeError) as error:
            self.status.setText("Inventory was not saved: " + str(error))
            return
        self._dirty = False
        self._controls()
        self.status.setText("Reviewed metadata saved. No tools were changed or executed.")

    def closeEvent(self, event):
        if self._job is not None:
            self._cancel()
            event.ignore()
            return
        super().closeEvent(event)
