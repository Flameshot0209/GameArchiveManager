"""Explicit production metadata discovery (no game transfers or writes)."""
from threading import Event
from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
                               QCheckBox, QTableWidget, QTableWidgetItem, QHeaderView)


class _DiscoveryWorker(QThread):
    progress = Signal(str)
    results = Signal(object)
    failure = Signal(str)

    def __init__(self, platform, versions, aliases, parent=None, *, discoverer=None):
        super().__init__(parent)
        self.platform, self.versions, self.aliases = platform, versions, aliases
        self.cancel = Event()
        if discoverer is None:
            from .vimm_discovery import discover as discoverer
        self.discoverer = discoverer

    def run(self):
        try:
            self.results.emit(self.discoverer(self.platform, self.versions, self.aliases,
                cancelled=self.cancel.is_set, progress=self.progress.emit))
        except Exception as exc:
            self.failure.emit(str(exc))


class VimmDiscoveryDialog(QDialog):
    def __init__(self, platform, versions, aliases, parent=None, *, discoverer=None):
        super().__init__(parent)
        self.setWindowTitle("Vimm's Lair - Release Discovery")
        self.resize(1050, 580)
        root = QVBoxLayout(self)
        notice = QLabel("Public listing metadata only. Vimm's download hosts disallow automated crawling; "
                        "GAM will not queue their files. A matching listing is not an authorized download. "
                        "Permitted acquisition catalogs remain available separately.")
        notice.setWordWrap(True)
        root.addWidget(notice)
        self.status = QLabel("Checking public metadata access...")
        self.status.setWordWrap(True)
        root.addWidget(self.status)
        self.unmatched = QCheckBox("Only unmatched or multiple matches")
        self.unmatched.toggled.connect(self._render)
        root.addWidget(self.unmatched)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(("Library game", "Matching public releases", "Published size", "Review"))
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        root.addWidget(self.table, 1)
        row = QHBoxLayout()
        row.addStretch()
        self.close_button = QPushButton("Stop After Current Request")
        self.close_button.clicked.connect(self.reject)
        row.addWidget(self.close_button)
        root.addLayout(row)
        self.matches = ()
        self.worker = _DiscoveryWorker(platform, versions, aliases, self, discoverer=discoverer)
        self.worker.progress.connect(self.status.setText)
        self.worker.results.connect(self._received)
        self.worker.failure.connect(self._failed)
        self.worker.finished.connect(self._finished)
        self.worker.start()

    def _received(self, matches):
        self.matches = matches
        self._render()
        found = sum(bool(row.candidates) for row in matches)
        self.status.setText(f"{found} of {len(matches)} pending games have public listing matches. "
                            "No files were queued or downloaded.")

    def _failed(self, message):
        self.status.setText("Discovery stopped: " + message)

    def _finished(self):
        self.close_button.setText("Close")

    def _render(self, *_):
        rows = [row for row in self.matches if not self.unmatched.isChecked() or
                len(row.candidates) != 1 or row.status == "Edition needs review"]
        self.table.setRowCount(len(rows))
        for i, row in enumerate(rows):
            descriptions = [" | ".join(filter(None, (c.title, c.region, c.revision))) for c in row.candidates]
            values = (row.title, "; ".join(descriptions) or "-", "; ".join(c.size or "Unknown" for c in row.candidates) or "Unknown", row.status)
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                self.table.setItem(i, col, item)

    def reject(self):
        if self.worker.isRunning():
            self.worker.cancel.set()
            self.status.setText("Stopping after the current bounded metadata request...")
            return
        super().reject()

    def closeEvent(self, event):
        if self.worker.isRunning():
            self.reject()
            event.ignore()
            return
        super().closeEvent(event)
