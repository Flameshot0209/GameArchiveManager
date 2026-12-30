"""Read-only console acquisition preparation from the actual saved generated library."""
import sqlite3

from PySide6.QtWidgets import QWidget, QVBoxLayout, QComboBox, QLabel, QListWidget

from .grid_adapter import LibraryGridAdapter
from .pending_download_review import read_pending_snapshot


class PendingAcquisitionPanel(QWidget):
    """Display exact eligible pending preferred versions; never invent a source."""
    def __init__(self, placement):
        super().__init__()
        self.placement = placement
        self.setWindowTitle("Pending Acquisition")
        self.setStyleSheet("""
            QLabel { color: #e3e9f0; }
            QComboBox, QListWidget, QComboBox QAbstractItemView {
                color: #e3e9f0; background: #1b2636; border: 1px solid #52647a;
                selection-background-color: #1d579d; selection-color: #ffffff;
            }
            QComboBox { padding: 4px; }
        """)
        layout = QVBoxLayout(self)
        self.console = QComboBox()
        self.console.setAccessibleName("Console")
        layout.addWidget(self.console)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        layout.addWidget(self.summary)
        self.games = QListWidget()
        layout.addWidget(self.games, 1)
        self.console.currentIndexChanged.connect(self.refresh)
        self.set_placement(placement)

    def set_placement(self, placement):
        self.placement = placement
        selected = self.console.currentText()
        with placement.admission("indexing"):
            records = LibraryGridAdapter(placement.require_library()).load()
        consoles = sorted({v["platform"] for g in records for v in g["versions"]})
        self.console.blockSignals(True)
        self.console.clear()
        self.console.addItems(consoles)
        index = self.console.findText(selected)
        if index >= 0:
            self.console.setCurrentIndex(index)
        self.console.blockSignals(False)
        self.refresh()

    def refresh(self, *_):
        self.games.clear()
        if not self.console.currentText():
            self.summary.setText("No console versions in this library.")
            return
        try:
            with self.placement.admission("indexing"):
                snapshot = read_pending_snapshot(self.placement.require_library(),
                    platform=self.console.currentText(), development_mode=True)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            self.summary.setText(f"Pending preparation unavailable: {exc}")
            return
        rows = [r for r in snapshot.rows if r.status == "pending"]
        for row in rows:
            title = row.version.title
            self.games.addItem(title)
        self.summary.setText(f"{len(rows)} pending preferred versions. "
                             "No authorized source profile is configured for this library; no transfer can start.")
