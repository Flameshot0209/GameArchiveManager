"""Isolated Qt progress surface for generated managed manual reviews.

This widget is read-only. A controller can explicitly refresh it after a
generated callback or review action, including after a review window closes.
No transport, timer, workers or production queue integration is performed.
"""
import sqlite3

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QAbstractItemView, QLabel, QProgressBar, QPushButton,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from .fixture_managed_review import FixtureManagedReview

_KIND = {
    "saved_review": "Saved review",
    "prepared": "Prepared — not started",
    "started": "Generated request active",
    "terminal": "Generated request ended",
    "historical": "Historical record only",
    "reconciliation_required": "Reconciliation required",
}
_STATUS = {
    "needs_review": "Needs review", "review_open": "Review open", "deferred": "Decide later",
    "transferring": "Transfer recorded", "verification_pending": "Verification pending",
    "extraction_intent_ready": "Verified fixture intent",
    "extraction_queue_prepared": "Queue handoff prepared",
    "extraction_queued": "Queue acknowledgement recorded",
    "cancelled": "Cancelled", "failed": "Failed",
}
_ERROR_TYPES = (ValueError, PermissionError, OSError, RuntimeError, sqlite3.Error)


class FixtureManagedProgressPanel(QWidget):
    def __init__(self, controller, *, development_mode=False, parent=None):
        if development_mode is not True:
            raise PermissionError("Explicit development-only progress panel required.")
        if type(controller) is not FixtureManagedReview:
            raise ValueError("Exact managed fixture controller required.")
        super().__init__(parent)
        self._controller = controller
        self.snapshot = None
        self.setWindowTitle("Manual transfer progress — generated fixtures only")
        layout = QVBoxLayout(self)
        self.notice = QLabel("Generated fixture records only. No real downloads or storage reservations.")
        self.notice.setTextFormat(Qt.TextFormat.PlainText)
        self.notice.setWordWrap(True)
        layout.addWidget(self.notice)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(("Game", "Request evidence", "Recorded status", "Review window",
                                              "Progress evidence", "Reported progress"))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setSortingEnabled(False)
        self.table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.table)
        self.feedback = QLabel()
        self.feedback.setWordWrap(True)
        self.feedback.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.feedback)
        self.refresh_button = QPushButton("Refresh recorded progress")
        self.refresh_button.clicked.connect(self.refresh)
        layout.addWidget(self.refresh_button)
        self.refresh()

    def refresh(self):
        """Clear stale visuals on read failure rather than showing old live progress."""
        selected = self.table.currentRow()
        flag_id = (self.snapshot.rows[selected].row.flag.flag_id
                   if self.snapshot is not None and 0 <= selected < len(self.snapshot.rows) else None)
        try:
            snapshot = self._controller.capture()
        except _ERROR_TYPES as exc:
            self.snapshot = None
            self.table.setRowCount(0)
            self.feedback.setText(f"Progress unavailable; refresh explicitly. {exc}")
            return False
        self.snapshot = snapshot
        self.table.setRowCount(0)
        self.table.setRowCount(len(snapshot.rows))
        for index, item in enumerate(snapshot.rows):
            flag = item.row.flag
            values = (
                item.row.search.target.title, _KIND[item.kind], _STATUS.get(flag.status, flag.status),
                "Open" if flag.session_open else "Closed", item.progress_text,
            )
            for column, value in enumerate(values):
                self.table.setItem(index, column, QTableWidgetItem(value))
            percent = item.live_percent
            if percent is not None:
                bar = QProgressBar()
                bar.setRange(0, 1000)
                bar.setValue(round(percent * 10))
                bar.setFormat(f"{percent:.1f}%")
                self.table.setCellWidget(index, 5, bar)
            elif item.kind == "started":
                bar = QProgressBar()
                bar.setRange(0, 0)
                bar.setTextVisible(False)
                bar.setToolTip("Generated request is active; browser total unknown.")
                self.table.setCellWidget(index, 5, bar)
            else:
                self.table.setItem(index, 5, QTableWidgetItem("Not live / unknown"))
            if flag.flag_id == flag_id:
                self.table.setCurrentCell(index, 0)
        self.table.resizeColumnsToContents()
        self.feedback.setText(f"Recorded journal revision {snapshot.revision}. "
                              "A completed transfer is not proof of verification or extraction.")
        return True
