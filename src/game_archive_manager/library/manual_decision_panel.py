"""Isolated Qt saved-search review UI for generated decision sidecars only.

An explicit open creates a review session. Closing an unbound session records
Decide Later; a bound historical transfer is preserved. Candidate selection is
advisory, no browser or download control is present. No production integration.
"""
import sqlite3

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (QAbstractItemView, QHBoxLayout, QLabel, QPlainTextEdit,
    QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from .manual_decision_review import ManualDecisionReview, DecisionReviewRow

_ERROR_TYPES = (ValueError, PermissionError, OSError, RuntimeError, sqlite3.Error)
_STATUS_LABELS = {
    "needs_review": "Needs review", "review_open": "Review session open",
    "deferred": "Decide later", "transferring": "Transfer recorded",
    "verification_pending": "Verification pending", "extraction_intent_ready": "Verified fixture intent",
    "extraction_queue_prepared": "Queue handoff prepared", "extraction_queued": "Queue acknowledgement recorded",
    "cancelled": "Transfer cancelled", "failed": "Transfer failed",
}


def _label():
    label = QLabel()
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


def _table(columns):
    table = QTableWidget(0, len(columns))
    table.setHorizontalHeaderLabels(columns)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    table.setSortingEnabled(False)
    return table


def _status(row):
    return _STATUS_LABELS.get(row.flag.status, row.flag.status)


def _display(value):
    return "Unknown" if value is None else value or "Default / not specified"


class SavedSearchWindow(QWidget):
    closed = Signal(str)

    def __init__(self, controller, row, *, development_mode=False, parent=None):
        if development_mode is not True:
            raise PermissionError("Explicit development-only saved-search window required.")
        if type(controller) is not ManualDecisionReview or type(row) is not DecisionReviewRow or not row.flag.session_open:
            raise ValueError("Exact opened fixture review required.")
        # A widget never silently claims a different persisted session.
        if controller.refresh_open_search(row) != row:
            raise ValueError("Opened review changed before display; refresh explicitly.")
        super().__init__(parent, Qt.WindowType.Window)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self._controller, self._row = controller, row
        self._dismiss_without_write = False
        self._ended = False
        self._choice = None
        self.setWindowTitle("Saved source search — development only")
        layout = QVBoxLayout(self)
        self.summary, self.progress, self.feedback = _label(), _label(), _label()
        layout.addWidget(self.summary)
        layout.addWidget(self.progress)
        self.candidates = _table(("Candidate ID", "Title", "Region", "Language", "Recorded result"))
        layout.addWidget(self.candidates)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        layout.addWidget(self.details)
        layout.addWidget(self.feedback)
        buttons = QHBoxLayout()
        self.refresh_button = QPushButton("Refresh recorded session")
        self.choose_button = QPushButton("Select candidate for review")
        self.close_button = QPushButton("Decide later")
        self.dismiss_button = QPushButton("Leave unresolved without writing")
        self.dismiss_button.hide()
        for button in (self.refresh_button, self.choose_button, self.close_button, self.dismiss_button):
            buttons.addWidget(button)
        layout.addLayout(buttons)
        self.candidates.currentCellChanged.connect(self._details)
        self.refresh_button.clicked.connect(self._refresh)
        self.choose_button.clicked.connect(self._choose)
        self.close_button.clicked.connect(self.close)
        self.dismiss_button.clicked.connect(self._dismiss)
        self._render()
        self.feedback.setText("Recorded search results — selecting a candidate does not initiate a download.")

    def _render(self):
        row = self._row
        saved = row.search
        self.summary.setText(f"{saved.target.title} | {saved.target.platform} | Version {saved.target.version_id}\n"
            f"Source: {saved.result.query.source_id} | Recorded revision: {saved.result.source_revision}\n"
            f"Saved search: {' / '.join(saved.result.query.title_keys)} | {_status(row)}")
        self.progress.setText(row.historical_progress + " — historical, not live worker activity")
        self.close_button.setText("Decide later" if row.flag.status == "review_open" else "Close review")
        self.candidates.blockSignals(True)
        try:
            self.candidates.clearContents()
            self.candidates.setRowCount(len(saved.selection.decisions))
            for i, decision in enumerate(saved.selection.decisions):
                c = decision.candidate
                values = (c.candidate_id, c.title, _display(c.region),
                          ", ".join(c.languages) or "Unknown", decision.status)
                for j, value in enumerate(values):
                    self.candidates.setItem(i, j, QTableWidgetItem(value))
            self.candidates.clearSelection()
            self.candidates.setCurrentCell(-1, -1)
        finally:
            self.candidates.blockSignals(False)
        self._choice = None
        self._details()

    def _details(self, *_):
        self._choice = None
        index = self.candidates.currentRow()
        decisions = self._row.search.selection.decisions
        if not 0 <= index < len(decisions):
            self.choose_button.setEnabled(False)
            self.details.setPlainText("Select a candidate to inspect recorded release and identity evidence.")
            return
        decision = decisions[index]
        c = decision.candidate
        self.choose_button.setEnabled(not self._ended and c.candidate_id in self._row.selectable_candidate_ids)
        rank = "Not eligible" if decision.rank is None else str(decision.rank)
        self.details.setPlainText("\n".join((
            f"Candidate: {c.candidate_id}", f"Title: {c.title}", f"Console: {c.platform}",
            f"Edition: {_display(c.edition)}", f"Revision: {_display(c.revision)}", f"Disc: {_display(c.disc)}",
            f"Languages: {', '.join(c.languages) or 'Unknown'}", f"Region: {_display(c.region)}",
            f"Archive format: {_display(c.archive_format)}", f"Output formats: {', '.join(c.output_formats) or 'Unknown'}",
            f"Recorded result: {decision.status}", f"Recorded priority rank: {rank}",
            f"Matched versions: {', '.join(decision.matched_version_ids) or 'None'}",
            f"Matched packages: {', '.join(decision.matched_package_ids) or 'None'}",
        )))

    def _choose(self):
        index = self.candidates.currentRow()
        decisions = self._row.search.selection.decisions
        if not 0 <= index < len(decisions):
            return
        try:
            self._choice = self._controller.choose_candidate(self._row, decisions[index].candidate.candidate_id)
            self.feedback.setText(f"Selected {self._choice.candidate.candidate_id} for review. No transfer started.")
        except _ERROR_TYPES as exc:
            self._choice = None
            self.feedback.setText(str(exc))
            self.choose_button.setEnabled(False)

    def _refresh(self):
        try:
            self._row = self._controller.refresh_open_search(self._row)
            self._render()
            self.feedback.setText("Recorded session refreshed. Choose explicitly; no new search or transfer started.")
            self.dismiss_button.hide()
            return True
        except _ERROR_TYPES as exc:
            self.feedback.setText(str(exc))
            self.choose_button.setEnabled(False)
            # Only confirmed absent/superseded sessions can close as ended.
            try:
                current = next((r for r in self._controller.capture().rows
                    if r.flag.flag_id == self._row.flag.flag_id), None)
                if (current is None or not current.flag.session_open
                        or current.flag.session_id != self._row.flag.session_id):
                    self._ended = True
                    self.feedback.setText("This saved session was already closed or replaced. Closing now makes no decision change.")
                    self.close_button.setText("Close ended review")
                    return False
            except _ERROR_TYPES:
                pass
            self.dismiss_button.show()
            return False

    def _dismiss(self):
        # An explicit fallback for unavailable persistence. Never claim defer.
        self._dismiss_without_write = True
        self.close()

    def closeEvent(self, event):
        if self._ended or self._dismiss_without_write:
            event.accept()
            self.closed.emit("Review ended without a new decision." if self._ended else
                             "Review left unresolved; no close decision recorded.")
            return
        try:
            changed = self._controller.close_saved_search(self._row, confirmed=True)
        except _ERROR_TYPES:
            # Never silently retry a stale close with a new global revision.
            # Refresh, display the new state, and require a second close action.
            if self._refresh():
                self.feedback.setText("Recorded state changed. Review it, then close again to confirm.")
            event.ignore()
            return
        event.accept()
        self.closed.emit("Decide later — flag retained." if changed.flag.status == "deferred"
                         else "Review closed; recorded transfer evidence retained.")


class ManualDecisionPanel(QWidget):
    def __init__(self, controller, *, development_mode=False, parent=None):
        if development_mode is not True:
            raise PermissionError("Explicit development-only decision panel required.")
        if type(controller) is not ManualDecisionReview:
            raise ValueError("Exact development manual decision controller required.")
        super().__init__(parent)
        self._controller = controller
        self._rows = ()
        self._view_valid = False
        self._window = None
        self.setWindowTitle("Manual download decisions — development only")
        layout = QVBoxLayout(self)
        self.summary, self.feedback = _label(), _label()
        layout.addWidget(self.summary)
        self.table = _table(("Game", "Console", "Source", "Recorded decision", "Recorded progress"))
        layout.addWidget(self.table)
        layout.addWidget(self.feedback)
        buttons = QHBoxLayout()
        self.refresh_button = QPushButton("Refresh flags")
        self.open_button = QPushButton("Open saved search")
        buttons.addWidget(self.refresh_button)
        buttons.addWidget(self.open_button)
        layout.addLayout(buttons)
        self.table.currentCellChanged.connect(self._selection)
        self.table.itemDoubleClicked.connect(lambda *_: self._open())
        self.refresh_button.clicked.connect(self.refresh)
        self.open_button.clicked.connect(self._open)
        self.refresh()

    def refresh(self):
        previous = self.table.currentRow()
        flag_id = self._rows[previous].flag.flag_id if 0 <= previous < len(self._rows) else None
        try:
            view = self._controller.capture()
        except _ERROR_TYPES as exc:
            self.feedback.setText(str(exc))
            self._view_valid = False
            self.open_button.setEnabled(False)
            return
        self._rows = view.rows
        self._view_valid = True
        self.summary.setText(f"{len(view.rows)} recorded decision flags | Revision {view.revision}\n"
                             "Historical records only; no live downloads or automatic retries.")
        self.table.blockSignals(True)
        try:
            self.table.clearContents()
            self.table.setRowCount(len(self._rows))
            self.table.clearSelection()
            self.table.setCurrentCell(-1, -1)
            for i, row in enumerate(self._rows):
                values = (row.search.target.title, row.search.target.platform,
                          row.search.result.query.source_id, _status(row), row.historical_progress)
                for j, value in enumerate(values):
                    self.table.setItem(i, j, QTableWidgetItem(value))
                if row.flag.flag_id == flag_id:
                    self.table.setCurrentCell(i, 0)
        finally:
            self.table.blockSignals(False)
        self._selection()

    def _selection(self, *_):
        index = self.table.currentRow()
        row = self._rows[index] if 0 <= index < len(self._rows) else None
        self.open_button.setText("Resume saved review" if row and row.flag.session_open else "Open saved search")
        self.open_button.setEnabled(self._view_valid and self._window is None and row is not None
                                    and (row.can_open or row.flag.session_open))

    def _open(self):
        if not self.open_button.isEnabled():
            return
        opened = None
        try:
            row = self._rows[self.table.currentRow()]
            if row.flag.session_open:
                # Explicit retry after restart: resume the same persisted session;
                # no new session or journal write and no implicit state adoption.
                resumed = self._controller.refresh_open_search(row)
                if resumed != row:
                    raise ValueError("Saved review changed; refresh and choose again.")
                opened = resumed
            else:
                opened = self._controller.open_saved_search(row, confirmed=True)
            window = SavedSearchWindow(self._controller, opened, development_mode=True, parent=self)
        except _ERROR_TYPES as exc:
            self.feedback.setText(str(exc) + (" Review window did not open; session needs explicit recovery." if opened is not None else ""))
            self.refresh()
            return
        self._window = window
        window.closed.connect(self._closed)
        window.resize(940, 560)
        window.show()
        self.refresh()

    def _closed(self, message):
        self._window = None
        self.feedback.setText(message)
        self.refresh()

    def closeEvent(self, event):
        if self._window is not None and not self._window.close():
            event.ignore()
            return
        event.accept()
