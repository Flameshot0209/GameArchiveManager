"""Explicit, read-only Master Library connection panel for the desktop application.

No databases are created merely by constructing this widget. Users can choose
an existing SQLite library or create a *blank development* library on demand.
All display records come through the existing LibraryGridAdapter API.
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .database import LibraryDatabase
from .digital import DigitalArchive
from .grid_adapter import LibraryGridAdapter
from .grid_view import MasterLibraryGrid
from .physical import PhysicalCollection
from .main_import_dialog import DevelopmentLibraryImportDialog


def default_development_database() -> Path:
    """Return a project-local path, never an archive drive or master spreadsheet."""
    project_root = Path(__file__).resolve().parents[3]
    return project_root / "data" / "development_library.sqlite3"


class ConnectedLibraryPanel(QWidget):
    """Host the tested grid while keeping database discovery explicit and safe."""

    def __init__(self, parent=None, *, development_path=None):
        super().__init__(parent)
        self.setObjectName("connectedLibraryPanel")
        self.development_path = Path(
            development_path if development_path is not None else default_development_database()
        )
        self.library_path: Path | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        actions = QHBoxLayout()
        actions.setContentsMargins(18, 10, 18, 0)
        actions.setSpacing(10)

        self.connection_status = QLabel("No library connected. Choose an existing library or create a blank development library.")
        self.connection_status.setObjectName("connectionStatus")
        self.connection_status.setWordWrap(True)
        actions.addWidget(self.connection_status, 1)

        self.create_button = QPushButton("Create Empty Development Library")
        self.create_button.setObjectName("createDevelopmentLibrary")
        self.create_button.setToolTip("Creates a new empty SQLite library inside the development project. Does not import games.")
        actions.addWidget(self.create_button)

        self.open_button = QPushButton("Open SQLite Library")
        self.open_button.setObjectName("openLibrary")
        self.open_button.setToolTip("Read an existing Game Archive Manager database without changing it.")
        actions.addWidget(self.open_button)

        self.import_button = QPushButton("Import Spreadsheet...")
        self.import_button.setObjectName("importSpreadsheetIntoDevelopment")
        self.import_button.setToolTip(
            "Import CSV/Excel into the connected development library only. "
            "Every row and final write must be confirmed."
        )
        self.import_button.setEnabled(False)
        actions.addWidget(self.import_button)

        self.packages_button = QPushButton("View Collections...")
        self.packages_button.setObjectName("viewSavedCollections")
        self.packages_button.setToolTip("Open read-only expandable collections in the current SQLite library.")
        self.packages_button.setEnabled(False)
        actions.addWidget(self.packages_button)

        self.refresh_button = QPushButton("Refresh")
        self.refresh_button.setObjectName("refreshLibrary")
        self.refresh_button.setEnabled(False)
        actions.addWidget(self.refresh_button)
        root.addLayout(actions)

        self.grid = MasterLibraryGrid(self)
        root.addWidget(self.grid, 1)

        self.create_button.clicked.connect(self.create_development_library)
        self.open_button.clicked.connect(self._choose_database)
        self.refresh_button.clicked.connect(self.refresh)
        self.import_button.clicked.connect(self.open_spreadsheet_import)
        self.packages_button.clicked.connect(self.open_saved_collections)
        self._packages_window = None
        self._import_dialog = None

        self.setStyleSheet("""
            QWidget#connectedLibraryPanel { background: #151e2a; }
            QLabel#connectionStatus {
                font-family: 'Segoe UI'; font-size: 12px; color: #b4c9e0;
            }
            QPushButton {
                font-family: 'Segoe UI'; font-size: 12px;
                color: #e9f2ff; background: #263c58;
                border: 1px solid #43648a; border-radius: 6px;
                min-height: 32px; padding: 4px 12px;
            }
            QPushButton:hover { background: #315783; }
            QPushButton:disabled { color: #8994a6; background: #243041; }
            QPushButton#createDevelopmentLibrary { background: #1256a5; border-color: #2374d4; }
            QPushButton#createDevelopmentLibrary:hover { background: #1966c1; }
        """)

        # Existing development database is displayed read-only. Never initialize
        # or alter a missing database during normal application startup.
        if self.development_path.is_file():
            self.open_database(self.development_path)

    def _choose_database(self):
        selected, _ = QFileDialog.getOpenFileName(
            self, "Open Master Library Database", str(self.development_path.parent),
            "SQLite database (*.sqlite3 *.db);;All files (*)",
        )
        if selected:
            self.open_database(selected)

    def open_database(self, path) -> bool:
        """Connect to an existing, compatible database without writing to it."""
        candidate = Path(path)
        try:
            # load() itself uses SQLite's read-only/query-only mode.
            records = LibraryGridAdapter(candidate).load()
        except Exception as exc:
            # Importantly, keep the previously connected, working library visible.
            self.connection_status.setText(f"Could not open library: {exc}")
            self.connection_status.setToolTip(str(exc))
            return False

        self.grid.set_library(records)
        self.library_path = candidate
        self.refresh_button.setEnabled(True)
        self.packages_button.setEnabled(True)
        self.import_button.setEnabled(
            self._import_dialog is None and
            candidate.resolve() == self.development_path.resolve()
        )
        self.create_button.setEnabled(not self.development_path.exists())
        self.connection_status.setText(f"Library: {candidate.name}  |  {len(records)} games  |  Read-only display")
        self.connection_status.setToolTip(str(candidate.resolve()))
        return True

    def create_development_library(self) -> bool:
        """Explicitly create a blank development database, never overwrite one."""
        target = self.development_path
        if target.exists():
            # If already present, only attempt a read-only connection.
            return self.open_database(target)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            LibraryDatabase(target).initialize()
            PhysicalCollection(target).initialize()
            DigitalArchive(target).initialize()
        except Exception as exc:
            self.connection_status.setText(f"Could not create development library: {exc}")
            return False
        return self.open_database(target)

    def open_saved_collections(self) -> bool:
        """Inspect saved collection relationships without database writes."""
        if self.library_path is None or not self.library_path.is_file():
            return False
        from .package_tree_view import PackageTreeWindow
        self._packages_window = PackageTreeWindow(self.library_path)
        self._packages_window.show()
        return True

    def open_spreadsheet_import(self) -> bool:
        """Open a review window only for the explicit development database."""
        if (self.library_path is None or not self.library_path.is_file() or
                self.library_path.resolve() != self.development_path.resolve()):
            return False
        if self._import_dialog is not None:
            self._import_dialog.raise_()
            self._import_dialog.activateWindow()
            return True
        self._import_dialog = DevelopmentLibraryImportDialog(
            self.development_path, self.development_path.parent / "import_backups",
            self, on_imported=self._after_import,
        )
        self._import_dialog.finished.connect(self._finish_import_dialog)
        self.open_button.setEnabled(False)
        self.create_button.setEnabled(False)
        self.import_button.setEnabled(False)
        self._import_dialog.show()
        return True

    def _after_import(self):
        """Refresh the same development library after an approved transaction."""
        if (self.library_path is not None and
                self.library_path.resolve() == self.development_path.resolve()):
            self.refresh()

    def _finish_import_dialog(self, _result):
        self._import_dialog = None
        self.open_button.setEnabled(True)
        self.create_button.setEnabled(not self.development_path.exists())
        self.import_button.setEnabled(
            self.library_path is not None and self.library_path.is_file() and
            self.library_path.resolve() == self.development_path.resolve()
        )

    def refresh(self) -> bool:
        """Reload the existing library; never change verified historical status."""
        if self.library_path is None:
            return False
        return self.open_database(self.library_path)
