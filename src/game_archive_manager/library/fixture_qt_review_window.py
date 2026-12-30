"""Visible, generated-only native source review window.

No address entry, script navigation, browser credentials, external websites, or
arbitrary URLs. The exact native page is owned by the transfer session, not by
this window; closing the view closes only the durable review.
"""
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QLabel, QPushButton, QVBoxLayout, QWidget
from PySide6.QtWebEngineWidgets import QWebEngineView
from shiboken6 import isValid

from .fixture_qt_download import FixtureQtDownload

_CONFIRM = {"confirmed": True}


class GeneratedSourceReviewWindow(QWidget):
    """Display the session's static candidate page; the user clicks its actual link."""
    closed = Signal()

    def __init__(self, session, *, development_mode=False):
        if development_mode is not True or type(session) is not FixtureQtDownload:
            raise PermissionError("Explicit generated native review window required.")
        super().__init__()
        self._session = session
        self._closed = False
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.setWindowTitle("Game Archive Manager — Generated source review")
        self.setMinimumSize(720, 455)
        self.resize(780, 535)
        layout = QVBoxLayout(self)
        self.feedback = QLabel()
        self.feedback.setWordWrap(True)
        self.feedback.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.feedback)
        self.view = QWebEngineView(self)
        self.view.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.view.setAcceptDrops(False)
        layout.addWidget(self.view, 1)
        self.close_button = QPushButton("Close review / decide later", self)
        self.close_button.clicked.connect(self.close)
        layout.addWidget(self.close_button)
        session.attach_visible_view(self.view, **_CONFIRM)
        session.changed.connect(self._update, Qt.ConnectionType.QueuedConnection)
        self._update()

    def open(self, *, confirmed=False):
        """Show the browser view before opening its one exact generated document."""
        if confirmed is not True:
            raise PermissionError("Explicit visible fixture opening required.")
        self.show()
        self._session.open_visible_review(**_CONFIRM)

    def _update(self):
        if self._closed:
            return
        status = self._session.status
        self.feedback.setText(status.message)
        # Once the document has authorized a request, retain native page ownership
        # but prevent additional clicks in this window while that request settles.
        if isValid(self.view):
            self.view.setEnabled(status.phase in ("prepared", "review_loading", "review_ready"))
        self.close_button.setText("Close review (transfer remains separate)" if status.phase in
                                  ("active", "completed", "cancelled", "failed", "reconciliation_required")
                                  else "Close review / decide later")

    def closeEvent(self, event):
        if self._closed:
            event.accept()
            return
        try:
            if self._session.review_open:
                self._session.close_review(**_CONFIRM)
        except (ValueError, PermissionError, RuntimeError, OSError) as exc:
            self.feedback.setText(f"Review closure refused: {exc}")
            event.ignore()
            return
        self._closed = True
        self._session.changed.disconnect(self._update)
        self.closed.emit()
        event.accept()
