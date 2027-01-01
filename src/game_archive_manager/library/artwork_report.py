"""Read-only retrieval diagnostics from admitted library and durable job snapshots."""
from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QComboBox, QLineEdit, QHBoxLayout, QVBoxLayout, QLabel,
    QPushButton, QTreeWidget, QTreeWidgetItem, QAbstractItemView,
    QFileDialog, QMessageBox,
)

from .artwork_removal_recovery import CANCELLATION


@dataclass(frozen=True)
class ArtworkReportRow:
    version_id: str
    title: str
    console: str
    edition: str
    source: str
    state: str
    attempts: int
    detail: str
    retryable: bool = False

    def cells(self):
        return (self.title, self.console, self.edition, self.source,
                self.state, str(self.attempts), self.detail)


def report_rows(versions, artwork_jobs, acquisition_jobs, has_cover):
    """Report every current version without decoding any image or changing work."""
    known = {v.version_id: v for v in versions}
    rows = []
    represented = set()

    def add(job, source):
        version = known.get(job.version_id)
        represented.add(job.version_id)
        cancelled = job.state == "failed" and job.error == CANCELLATION
        state = ("Removed" if version is None else "Cancelled" if cancelled else
                 {"pending": "Queued", "running": "Retrieving",
                  "complete": "Complete", "failed": "Needs review"}[job.state])
        receipt = job.receipts.get("artwork") or {}
        detail = job.error or receipt.get("provider") or receipt.get("status") or ""
        if not version:
            # Retain historical state, but never offer retries of removed titles.
            detail = f"{job.state}: {detail}"
        if version and has_cover(version.version_id) and job.state == "failed":
            detail = "Cover now present. " + detail
        rows.append(ArtworkReportRow(
            job.version_id, version.title if version else "Removed library version",
            version.platform if version else "", version.edition if version else "",
            source, state, job.attempts, detail,
            bool(version and source == "Online retrieval" and state == "Needs review"
                 and not has_cover(version.version_id))))

    for job in artwork_jobs:
        add(job, "Online retrieval")
    for job in acquisition_jobs:
        if job.stage == "artwork":
            add(job, "Acquisition")
    for version in known.values():
        if version.version_id not in represented:
            present = has_cover(version.version_id)
            rows.append(ArtworkReportRow(version.version_id, version.title, version.platform,
                version.edition, "Library", "Cover present" if present else "Not queued", 0,
                "" if present else "No artwork retrieval record"))
    return tuple(sorted(rows, key=lambda r: (r.title.casefold(), r.console, r.edition, r.source)))


HEADERS = ("Game", "Console", "Edition", "Source", "Status", "Attempts", "Details")


def _csv_text(value):
    # Do not let titles or transport error strings become spreadsheet formulas.
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith((chr(9), chr(13), chr(10))) else value


def export_report(path, rows):
    # Exclusive creation: never overwrite an archive, library, or previous report.
    with Path(path).open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(HEADERS)
        writer.writerows(tuple(_csv_text(cell) for cell in row.cells()) for row in rows)


class ArtworkReportDialog(QDialog):
    """Explicit refresh and export; retry only current, failed online requests."""
    def __init__(self, parent, snapshot, retry):
        super().__init__(parent)
        self.setWindowTitle("Artwork Retrieval Report")
        self.resize(1050, 560)
        self.snapshot, self.retry = snapshot, retry
        self.rows = self.visible_rows = ()
        layout = QVBoxLayout(self)
        filters = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search game, console, or details...")
        self.search.setClearButtonEnabled(True)
        self.console = QComboBox()
        self.state = QComboBox()
        self.state.addItems(("All statuses", "Needs review", "Queued", "Retrieving",
            "Complete", "Cover present", "Not queued", "Cancelled", "Removed"))
        refresh = QPushButton("Refresh")
        for widget in (self.search, self.console, self.state, refresh):
            filters.addWidget(widget, 1 if widget is self.search else 0)
        layout.addLayout(filters)
        self.table = QTreeWidget()
        self.table.setHeaderLabels(HEADERS)
        self.table.setRootIsDecorated(False)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setAlternatingRowColors(True)
        for i, width in enumerate((235, 75, 90, 130, 110, 65)):
            self.table.setColumnWidth(i, width)
        layout.addWidget(self.table, 1)
        self.detail = QLabel()
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.detail.setWordWrap(True)
        layout.addWidget(self.detail)
        controls = QHBoxLayout()
        self.retry_button = QPushButton("Retry Selected")
        export = QPushButton("Export Displayed CSV...")
        close = QPushButton("Close")
        for widget in (self.retry_button, export, close):
            controls.addWidget(widget)
        layout.addLayout(controls)
        self.search.textChanged.connect(self.render)
        self.console.currentTextChanged.connect(self.render)
        self.state.currentTextChanged.connect(self.render)
        self.table.itemSelectionChanged.connect(self.selection_changed)
        refresh.clicked.connect(self.reload)
        self.retry_button.clicked.connect(self.retry_selected)
        export.clicked.connect(self.export)
        close.clicked.connect(self.accept)
        self.reload()

    def reload(self):
        try:
            rows = self.snapshot()
        except (OSError, RuntimeError, ValueError) as exc:
            QMessageBox.warning(self, "Report unavailable", str(exc))
            return
        current = self.console.currentText()
        self.rows = rows
        self.console.blockSignals(True)
        self.console.clear()
        self.console.addItems(["All consoles"] + sorted({r.console for r in rows if r.console}))
        self.console.setCurrentText(current if self.console.findText(current) >= 0 else "All consoles")
        self.console.blockSignals(False)
        self.render()

    def render(self, *_):
        term = self.search.text().strip().casefold()
        console, state = self.console.currentText(), self.state.currentText()
        self.visible_rows = tuple(r for r in self.rows
            if (console == "All consoles" or r.console == console)
            and (state == "All statuses" or r.state == state)
            and (not term or term in " ".join(r.cells()).casefold()))
        self.table.setUpdatesEnabled(False)
        try:
            self.table.clear()
            items = []
            for i, row in enumerate(self.visible_rows):
                item = QTreeWidgetItem(row.cells())
                item.setData(0, Qt.ItemDataRole.UserRole, i)
                item.setToolTip(6, row.detail)
                items.append(item)
            self.table.addTopLevelItems(items)
        finally:
            self.table.setUpdatesEnabled(True)
        self.selection_changed()

    def selected(self):
        return tuple(self.visible_rows[i.data(0, Qt.ItemDataRole.UserRole)]
                     for i in self.table.selectedItems())

    def selection_changed(self):
        selected = self.selected()
        self.retry_button.setEnabled(any(r.retryable for r in selected))
        self.detail.setText(selected[0].detail if len(selected) == 1 else
                            f"{len(self.visible_rows)} displayed of {len(self.rows)} records.")

    def retry_selected(self):
        ids = tuple(dict.fromkeys(r.version_id for r in self.selected() if r.retryable))
        if ids:
            changed = self.retry(ids)
            self.reload()
            if changed is None:
                QMessageBox.warning(self, "Retry unavailable",
                                    "The request could not be queued. See Artwork status.")
            else:
                self.detail.setText(f"{changed} artwork requests queued for retry.")

    def export(self):
        path, _ = QFileDialog.getSaveFileName(self, "Export artwork retrieval report",
            "artwork-retrieval-report.csv", "CSV files (*.csv)",
            options=QFileDialog.Option.DontConfirmOverwrite)
        if not path:
            return
        try:
            export_report(path, self.visible_rows)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Report not exported", str(exc))
        else:
            QMessageBox.information(self, "Report exported", "Displayed records saved.")
