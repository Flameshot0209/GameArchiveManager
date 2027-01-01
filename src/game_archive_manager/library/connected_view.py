"""Explicit, read-only Master Library connection panel for the desktop application.

No databases are created merely by constructing this widget. Users can choose
an existing SQLite library or create a *blank development* library on demand.
All display records come through the existing LibraryGridAdapter API.
"""

from __future__ import annotations

from pathlib import Path
import sqlite3

from PySide6.QtCore import Qt, Slot, QTimer

from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QInputDialog,
    QDialog,
    QPlainTextEdit,
    QTabWidget,
    QHBoxLayout,
    QLabel,
    QMessageBox,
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
from .workspace_tabs import ControlMenu, WorkspaceTabs, compact_button


def default_development_database() -> Path:
    """Return a project-local path, never an archive drive or master spreadsheet."""
    project_root = Path(__file__).resolve().parents[3]
    return project_root / "data" / "development_library.sqlite3"


class ConnectedLibraryPanel(QWidget):
    """Host the tested grid while keeping database discovery explicit and safe."""

    def __init__(self, parent=None, *, development_path=None, generated_placement=None, compact_workspace=False, live_workspace=False, application_session=None):
        super().__init__(parent)
        self.setObjectName("connectedLibraryPanel")
        self._generated_placement = generated_placement
        self.application_session = application_session
        if application_session is not None:
            from .acquisition_session import AcquisitionSession
            if (type(application_session) is not AcquisitionSession or generated_placement is not None
                    or development_path is not None or not compact_workspace):
                raise ValueError("Select one explicit compact application acquisition session.")
            development_path = application_session.layout.library_database()
        self.live_workspace = bool(live_workspace and compact_workspace and generated_placement is not None)
        self._live_editor_base = None
        self.retained_scoped_artwork = []
        self.retained_scoped_titles = []
        self.retained_scoped_imports = []
        if generated_placement is not None:
            from .generated_library_placement import GeneratedLibraryPlacement
            if type(generated_placement) is not GeneratedLibraryPlacement or development_path is not None:
                raise ValueError("Exact generated library placement required; no external database path.")
            generated_placement.owned.checked_directory()
            self.development_path = generated_placement.path
        else:
            self.development_path = Path(
                development_path if development_path is not None else default_development_database()
            )
        self.library_path: Path | None = None

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.workspace_tabs = None
        self.pending_panel = None
        self.tool_discovery_panel = None
        self.existing_archive_panel = None
        self.archive_migration_panel = None
        self.conversion_panel = None
        self.media_setup_panel = None
        self.portable_creation_panel = None
        self.library_sync_panel = None
        self.retained_cleanup_panel = None
        self.help_panel = None
        self.legacy_cleanup_panel = None
        primary = self
        if compact_workspace:
            primary = QWidget()
            self.workspace_tabs = WorkspaceTabs(primary, "Library", self)
            outer.addWidget(self.workspace_tabs)
        root = QVBoxLayout(primary) if compact_workspace else outer
        root.setContentsMargins(4, 4, 4, 4)
        root.setSpacing(5)

        actions = QHBoxLayout()
        actions.setContentsMargins(18, 10, 18, 0)
        actions.setSpacing(10)

        self.connection_status = QLabel("No library connected. Choose an existing library or create a blank development library.")
        self.connection_status.setObjectName("connectionStatus")
        self.connection_status.setWordWrap(True)
        if compact_workspace:
            root.addWidget(self.connection_status)
        else:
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

        self.title_review_button = QPushButton("Review Titles...")
        self.title_review_button.setObjectName("openReadOnlyTitleReview")
        self.title_review_button.setToolTip(
            "Inspect game titles and reconciliation suggestions. "
            "Always read-only; no title edits or database migration."
        )
        self.title_review_button.setEnabled(False)
        actions.addWidget(self.title_review_button)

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
        artwork_actions = QHBoxLayout()
        artwork_actions.setContentsMargins(18, 0, 18, 0)
        self.artwork_button = QPushButton("Artwork..." if self.live_workspace else "Temporary Artwork Review...")
        self.artwork_button.setObjectName("openDisposableArtworkReview")
        self.artwork_button.setToolTip("Review front-cover assignments in a separate disposable snapshot. No save back.")
        self.artwork_button.setEnabled(False)
        artwork_actions.addWidget(self.artwork_button)
        self.details_button = QPushButton("Inspect Game & Preservation Details...")
        self.details_button.setObjectName("inspectLibraryPreservationDetails")
        self.details_button.setToolTip("View saved ownership, verification records and history for the selected game/version. Read-only.")
        self.details_button.setEnabled(False)
        artwork_actions.addWidget(self.details_button)
        if generated_placement is not None:
            self.import_recovery_button = QPushButton("Inspect Interrupted Import...")
            self.import_recovery_button.setObjectName("inspectGeneratedImportRecovery")
            self.import_recovery_button.setToolTip("Inspect stopped import evidence, create a separately confirmed pre-import copy, or review generated copies and exports. No live-library replacement.")
            self.import_recovery_button.clicked.connect(self.open_generated_import_recovery)
            artwork_actions.addWidget(self.import_recovery_button)
            self.generated_export_button = QPushButton("Export Generated Library...")
            self.generated_export_button.setObjectName("exportGeneratedLibrary")
            self.generated_export_button.setEnabled(False)
            self.generated_export_button.setToolTip("Write a new CSV or Excel snapshot to this generated runtime; never overwrite.")
            self.generated_export_button.clicked.connect(self.open_generated_export)
            artwork_actions.addWidget(self.generated_export_button)
            self.open_saved_test_button = QPushButton("Open Saved Test Library...")
            self.open_saved_test_button.setToolTip("Reopen a separately saved generated library receipt in this runtime.")
            self.open_saved_test_button.clicked.connect(self.open_saved_test_library)
            artwork_actions.addWidget(self.open_saved_test_button)
            self.pending_button = QPushButton("Pending Acquisition")
            self.pending_button.setEnabled(False)
            self.pending_button.clicked.connect(self.open_pending_acquisition)
            artwork_actions.addWidget(self.pending_button)
        if application_session is not None:
            self.pending_button = QPushButton("Acquisition")
            self.pending_button.clicked.connect(self.open_pending_acquisition)
            self.artwork_button.setText("Artwork...")
            self.title_review_button.setText("Edit Titles...")
            self.application_export_button = QPushButton("Export Library...")
            self.application_export_button.clicked.connect(self.open_application_export)
            self.tool_discovery_button = QPushButton("Discover Existing Tools...")
            self.tool_discovery_button.clicked.connect(self.open_tool_discovery)
            self.tool_discovery_button.setToolTip("Review existing BIOS, console setup and automation tools without executing or changing them.")
            artwork_actions.addWidget(self.tool_discovery_button)
            self.existing_archive_button = QPushButton("Find Existing Archives...")
            self.existing_archive_button.clicked.connect(self.open_existing_archive)
            artwork_actions.addWidget(self.existing_archive_button)
            self.archive_migration_button = QPushButton("Move Game Collection...")
            self.archive_migration_button.clicked.connect(self.open_archive_migration)
            artwork_actions.addWidget(self.archive_migration_button)
            self.retained_cleanup_button = QPushButton("Review Retained Originals...")
            self.retained_cleanup_button.clicked.connect(self.open_retained_cleanup)
            artwork_actions.addWidget(self.retained_cleanup_button)
            self.conversion_button = QPushButton("Convert Verified Archive...")
            self.conversion_button.clicked.connect(self.open_conversion)
            artwork_actions.addWidget(self.conversion_button)
            self.media_setup_button = QPushButton("Prepare Console Media...")
            self.media_setup_button.clicked.connect(self.open_media_setup)
            artwork_actions.addWidget(self.media_setup_button)
            self.library_sync_button = QPushButton("Retrieve Library from Other Edition...")
            self.library_sync_button.clicked.connect(self.open_library_sync)
            artwork_actions.addWidget(self.library_sync_button)
            self.portable_creation_button = None
            if application_session.layout.mode == "standard":
                self.portable_creation_button = QPushButton("Create Portable GAM...")
                self.portable_creation_button.clicked.connect(self.open_portable_creation)
                artwork_actions.addWidget(self.portable_creation_button)
            self.help_button = QPushButton("Help (F1)")
            self.help_button.clicked.connect(self.open_help)
            artwork_actions.addWidget(self.help_button)
            from PySide6.QtGui import QShortcut,QKeySequence
            self.help_shortcut = QShortcut(QKeySequence("F1"),self)
            self.help_shortcut.activated.connect(self.open_help)
            self.legacy_cleanup_button = QPushButton("Review Legacy Partial Downloads...")
            self.legacy_cleanup_button.clicked.connect(self.open_legacy_cleanup)
            artwork_actions.addWidget(self.legacy_cleanup_button)
            artwork_actions.addWidget(self.pending_button)
            artwork_actions.addWidget(self.application_export_button)
        artwork_actions.addStretch(1)
        root.addLayout(artwork_actions)
        if compact_workspace:
            groups = [(self.open_button, self.import_button, self.title_review_button,
                       self.packages_button, self.artwork_button, self.refresh_button)]
            if generated_placement is not None:
                groups.append((self.pending_button, self.open_saved_test_button, self.generated_export_button, self.import_recovery_button))
            if application_session is not None:
                groups.append((self.pending_button, self.application_export_button, self.tool_discovery_button, self.existing_archive_button, self.archive_migration_button, self.retained_cleanup_button, self.conversion_button, self.media_setup_button, self.legacy_cleanup_button))
                groups.append((self.library_sync_button,))
                if self.portable_creation_button is not None:
                    groups.append((self.portable_creation_button,))
                groups.append((self.help_button,))
            self.library_menu = ControlMenu("☰  Library", groups, self)
            # Menu is inserted beside the grid search after the grid is built.
            self.details_button.setText("Game Details")
            artwork_actions.removeWidget(self.details_button)
            compact_button(self.details_button)
            actions.addStretch(1)
            # Avoid imposing the concealed toolbar's former width.
            actions.setContentsMargins(4, 0, 4, 0)
            artwork_actions.setContentsMargins(0, 0, 0, 0)

        self.grid = MasterLibraryGrid(primary)
        if compact_workspace:
            self.grid.search_row.insertWidget(0, self.library_menu)
            self.grid.view_controls.insertWidget(1, self.details_button)
        root.addWidget(self.grid, 1)

        self.create_button.clicked.connect(self.create_development_library)
        self.open_button.clicked.connect(self._choose_database)
        self.refresh_button.clicked.connect(self.refresh)
        self.import_button.clicked.connect(self.open_spreadsheet_import)
        self.packages_button.clicked.connect(self.open_saved_collections)
        if compact_workspace and generated_placement is not None:
            self.title_review_button.setText("Edit Titles...")
            self.title_review_button.setToolTip("Edit a checked generated copy and save the reviewed changes to the Library.")
            self.title_review_button.clicked.connect(self.open_title_edit_sandbox)
        else:
            self.title_review_button.clicked.connect(self.open_title_review)
        self.artwork_button.clicked.connect(self.open_artwork_review)
        self._artwork_review_window = None
        self._details_dialog = None
        self.details_button.clicked.connect(self.open_preservation_details)
        self.grid.tree.itemSelectionChanged.connect(self._update_details_button)
        self.grid.tree.currentItemChanged.connect(self._update_details_button)
        self.grid.tree.itemCollapsed.connect(self._update_details_button)
        self.grid.tree.itemExpanded.connect(self._update_details_button)
        self.grid.tiles.itemSelectionChanged.connect(self._update_details_button)
        self.grid.tiles.currentItemChanged.connect(self._update_details_button)
        self.grid.search.textChanged.connect(self._update_details_button)
        self.grid.view_selector.currentIndexChanged.connect(self._update_details_button)
        self._title_review_window = None
        self._shared_application_title_storage = None
        self._sandbox_editor = None
        self._packages_window = None
        self._import_dialog = None
        if application_session is not None:
            from .manual_library_controls import ManualLibraryControls
            self.manual_controls = ManualLibraryControls(self, lambda:self.library_path,
                self._manual_storage, self._manual_changed)
            self.grid.view_controls.insertWidget(2,self.manual_controls.add_button)
            def tree_target(item):
                parent=item.parent()
                if parent is not None and (parent.isHidden() or not parent.isExpanded()):
                    return None
                return ((parent or item).data(0,Qt.ItemDataRole.UserRole),
                        item.data(0,Qt.ItemDataRole.UserRole) if parent is not None else None)
            def tile_target(item):
                from .tile_view import _GAME, _DISPLAYED
                return item.data(_GAME),item.data(_DISPLAYED)
            self.manual_controls.attach(self.grid.tree,tree_target)
            self.manual_controls.attach(self.grid.tiles,tile_target)
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self._close_sandbox)
            app.aboutToQuit.connect(self._close_artwork_review)
            app.aboutToQuit.connect(self._close_scoped_import_review)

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

        # The scoped pilot never opens or adopts a database by filename.
        # Other unqualified module actions remain unavailable only in this pilot.
        if self._generated_placement is not None:
            self.create_button.setText("Create Generated Sample Library")
            self.create_button.setToolTip("Create two synthetic game records in the exact selected runtime run.")
            self.open_button.setEnabled(False)
            self.open_button.setToolTip("External databases are not permitted in the scoped generated pilot.")
            self.import_button.setText("Import Spreadsheet..." if compact_workspace else "Preview Spreadsheet...")
            self.import_button.setToolTip("Review and save a generated library copy; original source remains read-only."
                                          if compact_workspace else "Read-only spreadsheet preview with a separate disposable import sandbox.")
            self.title_review_button.setToolTip("Edit a checked generated copy and save the reviewed result."
                                                if compact_workspace else "Read-only title inspection and scoped disposable sandbox edits.")
            self.packages_button.setToolTip("Read-only collection queries against the original generated database.")
            self.connection_status.setText("Generated library placement — create a sample library explicitly. "
                + ("Reviewed generated copies can be saved and reopened; production databases remain unavailable."
                   if compact_workspace else "External databases and permanent imports remain unavailable in this pilot."))
            self._refresh_generated_import_recovery_notice()
            if compact_workspace:
                from .generated_reviewed_library import reopen_active_library
                try:
                    restored = reopen_active_library(self._generated_placement)
                    if restored is not None:
                        placement, receipt = restored
                        if not self._activate_generated_copy(placement):
                            raise ValueError("Saved library loaded but could not be displayed.")
                        self.connection_status.setText("Saved library reopened.")
                        self.connection_status.setToolTip(str(receipt))
                except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                    self.connection_status.setText(f"Saved library could not be reopened: {exc}")
        # Normal application startup remains read-only.
        elif self.development_path.is_file():
            # Capture durable receipts before loading the catalog and cache.
            # A later poll reconciles only work committed during that load.
            if application_session is not None:
                self._last_acquisition_evidence = None
                self._last_artwork_evidence = None
                try:
                    initial_acquisition = self._acquisition_evidence(application_session.pipeline.jobs())
                    initial_artwork = self._artwork_evidence(application_session.artwork_pipeline.jobs())
                except (OSError, ValueError, RuntimeError, sqlite3.Error):
                    initial_acquisition = initial_artwork = None
                if self.open_database(self.development_path):
                    self._last_acquisition_evidence = initial_acquisition
                    self._last_artwork_evidence = initial_artwork
            else:
                self.open_database(self.development_path)
        if application_session is not None:
            self.open_button.setEnabled(False)
            self.open_button.setToolTip("This workspace is bound to its application-owned library.")
            self._last_acquisition_evidence = getattr(self, "_last_acquisition_evidence", None)
            self._last_artwork_evidence = getattr(self, "_last_artwork_evidence", None)
            self._application_timer = QTimer(self)
            self._application_timer.setInterval(500)
            self._application_timer.timeout.connect(self._poll_application_acquisition)
            self._application_timer.start()

    def _show_page(self, page, label):
        if self.workspace_tabs is not None:
            self.workspace_tabs.open_page(page, label)
        else:
            page.show()
            page.raise_()
            page.activateWindow()

    def _close_page(self, page):
        if page is not None:
            if self.workspace_tabs is not None:
                return self.workspace_tabs.close_page(page)
            return page.close()
        return True

    def _close_title_review(self):
        if self._title_review_window is not None:
            if self._close_page(self._title_review_window):
                self._title_review_window = None

    def _close_packages(self):
        if self._packages_window is not None:
            if self._close_page(self._packages_window):
                self._packages_window = None

    def _refresh_generated_import_recovery_notice(self):
        if self._generated_placement is None:
            return
        from .generated_import_recovery_view import candidate_anchors
        try:
            count = len(candidate_anchors(self._generated_placement.run.runtime))
            self.import_recovery_button.setText(
                f"Inspect Interrupted Import ({count})..." if count else "Inspect Interrupted Import...")
            self.import_recovery_button.setEnabled(True)
        except (OSError, ValueError):
            self.import_recovery_button.setEnabled(False)
            self.connection_status.setText("Generated import recovery receipt inventory unavailable; retain evidence.")

    def open_generated_import_recovery(self):
        if self._generated_placement is None or (self._import_dialog is not None and not self.live_workspace):
            self._notice("Close the spreadsheet preview before inspecting recovery.")
            return False
        from .generated_import_recovery_view import GeneratedImportRecoveryDialog
        try:
            dialog = GeneratedImportRecoveryDialog(self._generated_placement.run.runtime, self,
                resource_gate=self._generated_placement.resource_gate)
        except (OSError, ValueError, RuntimeError) as exc:
            self.connection_status.setText(f"Generated recovery inspection refused: {exc}")
            return False
        dialog.exec()
        dialog.deleteLater()
        self._refresh_generated_import_recovery_notice()
        return True

    def open_generated_export(self):
        if (self._generated_placement is None or self.library_path is None
                or (not self.live_workspace and (self._import_dialog is not None or self._sandbox_editor is not None))):
            self._notice("Export unavailable for the current library state.")
            return False
        try:
            self._scoped_source(self.library_path)
        except (ValueError, OSError) as exc:
            self.connection_status.setText(f"Generated export refused: {exc}")
            return False
        format_text, accepted = QInputDialog.getItem(
            self, "Export Generated Library", "Spreadsheet format:",
            ["Excel workbook (.xlsx)", "CSV (.csv)"], 0, False)
        if not accepted or format_text not in ("Excel workbook (.xlsx)", "CSV (.csv)"):
            return False
        kind = "xlsx" if format_text == "Excel workbook (.xlsx)" else "csv"
        answer = QMessageBox.question(
            self, "Create New Generated Export?",
            "Create a new spreadsheet and completion receipt inside this selected generated runtime. "
            "The connected sample library will not be changed, no existing files will be replaced, "
            "and this is not a complete database backup or restore file. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if answer != QMessageBox.StandardButton.Yes:
            return False
        from .generated_spreadsheet_export import export_generated_library
        try:
            self._scoped_source(self.library_path)
            result, receipt = export_generated_library(self._generated_placement, kind,
                development_mode=True, confirmed=True, resource_gate=self._generated_placement.resource_gate)
        except Exception as exc:
            self.connection_status.setText(f"Generated export refused: {exc}")
            return False
        self.connection_status.setText("Generated spreadsheet export completed and verified.")
        self.connection_status.setToolTip(result.file_path)
        QMessageBox.information(self, "Generated Export Completed",
                                f"Spreadsheet: {result.file_path}\n\nReceipt: {receipt}")
        return True

    def open_application_export(self):
        if self.application_session is None or self.library_path is None:
            return False
        try:
            source = self._scoped_source(self.library_path)
            filename, kind = QFileDialog.getSaveFileName(
                self, "Export Library", str(source.parent / "GAM-library.csv"),
                "CSV (*.csv);;Excel workbook (*.xlsx)")
            if not filename:
                return False
            extension = ".xlsx" if "xlsx" in kind else ".csv"
            destination = Path(filename)
            if not destination.suffix:
                destination = destination.with_suffix(extension)
            if destination.suffix.lower() != extension:
                raise ValueError("Filename extension must match selected export format.")
            from .spreadsheet_export import export_csv, export_xlsx
            result = (export_xlsx if extension == ".xlsx" else export_csv)(source, destination)
            self._notice(f"Export completed: {result.logical_games} games, {result.console_versions} versions.")
            self.connection_status.setToolTip(result.file_path)
            return True
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            self._notice(f"Export refused: {exc}")
            return False

    def _scoped_source(self, path):
        if self._generated_placement is not None:
            return self._generated_placement.require_library(path)
        if self.application_session is not None:
            expected = self.application_session.layout.library_database()
            if Path(path).absolute() != expected:
                raise ValueError("Application acquisition is bound to its owned library.")
        return Path(path)

    def _scoped_unavailable(self, name):
        if self._generated_placement is None:
            return False
        self.connection_status.setText(f"{name} is not qualified for this generated runtime pilot.")
        return True

    def _choose_database(self):
        if self._scoped_unavailable("External databases"):
            return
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
            candidate = self._scoped_source(candidate)
            # load() itself uses SQLite's read-only/query-only mode.
            records = LibraryGridAdapter(candidate).load()
            self._scoped_source(candidate)
        except Exception as exc:
            # Importantly, keep the previously connected, working library visible.
            self.connection_status.setText(f"Could not open library: {exc}")
            self.connection_status.setToolTip(str(exc))
            return False

        if not self.live_workspace and self.application_session is None:
            self._close_artwork_review()
        self._close_preservation_details()
        if self.library_path is not None and candidate.resolve() != self.library_path.resolve():
            if self.live_workspace and self._packages_window is not None:
                try:
                    self._packages_window.set_placement(self._generated_placement)
                except (OSError, ValueError, RuntimeError, sqlite3.Error):
                    self._close_packages()
            else:
                self._close_packages()
        if self.live_workspace or self.application_session is not None:
            self.grid.replace_preserving_view(records)
        else:
            self.grid.set_library(records)
        self.library_path = candidate
        if self.application_session is not None and self._packages_window is not None:
            try:
                self._packages_window.refresh()
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                self._notice(f"Collection refresh unavailable: {exc}")
        loaded = None
        if self.live_workspace or self.application_session is not None:
            loaded = self._refresh_live_artwork(records)
        if self.application_session is not None and self.application_session.auto_artwork:
            self._queue_missing_artwork(records, retry_revision=True, loaded=loaded)
        self._update_details_button()
        self.artwork_button.setEnabled(bool(records))
        self.refresh_button.setEnabled(True)
        if self._generated_placement is not None:
            self.generated_export_button.setEnabled(True)
            self.pending_button.setEnabled(True)
            if self.pending_panel is not None:
                try:
                    self.pending_panel.set_placement(self._generated_placement)
                except (OSError, ValueError, RuntimeError, sqlite3.Error):
                    self._close_page(self.pending_panel)
                    self.pending_panel = None
        if self.application_session is not None and self.pending_panel is not None:
            self.pending_panel.reload_plan()
        self.packages_button.setEnabled(True)
        self.title_review_button.setEnabled(True)
        if (not self.live_workspace and self._sandbox_editor is not None and
                self._sandbox_editor._sandbox_source != candidate.resolve()):
            self._close_sandbox()
        if (self._title_review_window is not None and
                self._title_review_window.service.database_path != candidate.resolve()):
            self._close_title_review()
        self.import_button.setEnabled(
            (self.live_workspace or self.application_session is not None or self._import_dialog is None) and candidate.resolve() == self.development_path.resolve()
        )
        self.create_button.setEnabled(not self.development_path.exists())
        if self.workspace_tabs is not None:
            self.create_button.setVisible(self.create_button.isEnabled())
        label = "Generated runtime library" if self._generated_placement is not None else "Library"
        self.connection_status.setText(f"{label}: {candidate.name}  |  {len(records)} games  |  Read-only display")
        self.connection_status.setToolTip(str(candidate.resolve()))
        return True

    def _manual_storage(self):
        from .application_title_storage import ApplicationTitleStorage
        if self.application_session is None:
            raise PermissionError("Manual management requires the application-owned library")
        storage=self._shared_application_title_storage
        if storage is None:
            storage=ApplicationTitleStorage(self.application_session.layout,session=self.application_session,resume=True)
            storage.create_session_baseline()
            self._shared_application_title_storage=storage
        else:
            # Keep one admitted recovery namespace for the lifetime of this
            # session; do not re-open and re-validate every historical SQLite
            # snapshot on each right-click. Actual writes retain full checks.
            storage.checked_target(storage.database,storage.backups)
        return storage

    def _manual_changed(self,gid,*,from_editor=False):
        if self.application_session is None or not gid:
            if not self.refresh():
                raise RuntimeError("Library committed; refresh the display manually")
            return
        session=self.application_session
        ids=gid if isinstance(gid,tuple) else (gid,)
        affected=[]
        all_records=[]
        platforms=set()
        collections_changed=False
        for game_id in ids:
            records=session.adapter.load(game_id=game_id)
            record=records[0] if records else None
            prior=self.grid._filter_records.get(game_id)
            affected.append((game_id,record,prior))
            all_records.extend(records)
            collections_changed |= bool((prior or {}).get("collections") or (record or {}).get("collections"))
            platforms.update(v["platform"] for item in (prior,record) if item for v in item["versions"])
        loaded=session.cache.load(all_records)
        for game_id,record,prior in affected:
            covers={v["id"]:loaded.images[v["id"]] for v in (record or {}).get("versions",())
                    if v["id"] in loaded.images}
            self.grid.replace_game(game_id,record,front_covers=covers)
            if self._artwork_review_window is not None:
                self._artwork_review_window.replace_game_record(game_id,record,covers)
            if self._title_review_window is not None:
                self._title_review_window.replace_game_record(game_id,record,prior)
        if self._packages_window is not None and collections_changed:
            self._packages_window.refresh()
        if self.pending_panel is not None:
            self.pending_panel.reload_plan(records=self.grid._filter_records.values(),affected_platforms=platforms)
        if session.auto_artwork:
            self._queue_missing_artwork(all_records,loaded=loaded)
        self._update_details_button()
        self.artwork_button.setEnabled(bool(self.grid._filter_records))
        self.connection_status.setText(f"Library: {self.library_path.name}  |  {len(self.grid._filter_records)} games  |  Read-only display")

    def _selected_details_target(self):
        """Use only the visible active-view selection and its exact stable IDs."""
        if self.library_path is None:
            return None
        if self.grid.view_selector.currentIndex() == 1:
            from .tile_view import _GAME, _DISPLAYED
            item = self.grid.tiles.currentItem()
            if item is None or item.isHidden() or not item.isSelected():
                return None
            gid, vid = item.data(_GAME), item.data(_DISPLAYED)
        else:
            item = self.grid.tree.currentItem()
            if item is None or item.isHidden() or not item.isSelected():
                return None
            parent = item.parent()
            if parent is not None and (parent.isHidden() or not parent.isExpanded()):
                return None
            gid = (parent if parent is not None else item).data(0, Qt.ItemDataRole.UserRole)
            vid = item.data(0, Qt.ItemDataRole.UserRole) if parent is not None else None
        return (gid, vid) if isinstance(gid, str) and gid else None

    @Slot()
    def _update_details_button(self, *_):
        available = self._selected_details_target() is not None
        self.details_button.setEnabled(available)


    @Slot()
    def _clear_preservation_details(self):
        if self._details_dialog is not None:
            self._details_overview.clear()
            self._details_history.clear()

    def _close_preservation_details(self):
        if self._details_dialog is not None:
            self._close_page(self._details_dialog)
            self._clear_preservation_details()

    def open_preservation_details(self) -> bool:
        """Read current metadata and historical verification; never inspect files."""
        target = self._selected_details_target()
        if target is None:
            return False
        from .library_preservation_details import read_library_preservation_details
        self._close_preservation_details()
        try:
            source = self._scoped_source(self.library_path)
            details = read_library_preservation_details(source, *target)
            self._scoped_source(source)
        except Exception as exc:
            self.connection_status.setText(f"Could not inspect saved game details: {exc}")
            return False
        # As in the existing title inspector, keep one parent-owned dialog.
        # Do not schedule deletion during Qt's close/focus event processing.
        if self._details_dialog is None:
            dialog = QDialog(self)
            dialog.setObjectName("libraryPreservationDetails")
            dialog.setWindowTitle("Game Archive Manager — Saved Game & Preservation Details")
            dialog.resize(790, 650)
            layout = QVBoxLayout(dialog)
            notice = QLabel("Read-only snapshot of stored evidence. Current file availability has not been checked.")
            notice.setWordWrap(True)
            layout.addWidget(notice)
            tabs = QTabWidget()
            tabs.setObjectName("libraryPreservationTabs")
            self._details_overview = QPlainTextEdit()
            self._details_overview.setObjectName("libraryPreservationOverview")
            self._details_overview.setReadOnly(True)
            self._details_history = QPlainTextEdit()
            self._details_history.setObjectName("libraryPreservationHistory")
            self._details_history.setReadOnly(True)
            tabs.addTab(self._details_overview, "Game and ownership")
            tabs.addTab(self._details_history, "Verification history")
            layout.addWidget(tabs, 1)
            close = QPushButton("Close")
            close.clicked.connect(dialog.close)
            layout.addWidget(close)
            dialog.finished.connect(self._clear_preservation_details)
            self._details_dialog = dialog
            self._details_tabs = tabs
        self._details_overview.setPlainText(details.overview)
        self._details_history.setPlainText(details.history)
        self._details_tabs.setCurrentIndex(0)
        self._show_page(self._details_dialog, "Game Details")
        return True

    def open_artwork_review(self) -> bool:
        """Explicitly open a disposable snapshot, not a persistent artwork store."""
        if self.library_path is None or not self.library_path.is_file():
            return False
        if self._generated_placement is not None:
            try:
                self._scoped_source(self.library_path)
            except (ValueError, OSError) as exc:
                self.connection_status.setText(f"Generated library scope refused: {exc}")
                return False
        if self._artwork_review_window is not None:
            self._show_page(self._artwork_review_window, "Artwork")
            return True
        try:
            source = self._scoped_source(self.library_path).resolve()
        except (ValueError, OSError) as exc:
            self.connection_status.setText(f"Generated library scope refused: {exc}")
            return False
        if self.live_workspace or self.application_session is not None:
            from .artwork_review import PersistentArtworkReviewPanel
            from .generated_live_artwork import open_live_artwork
            try:
                if self.application_session is not None:
                    from .artwork_review import ApplicationArtworkReviewPanel
                    # The session already admitted and verified the cache and
                    # loaded this exact live catalog. Reuse display data,
                    # not another full SQLite validation and image decode.
                    self.application_session.cache._ensure_open()
                    records = tuple(self.grid._filter_records.values())
                    viewer = ApplicationArtworkReviewPanel(records, session=self.application_session,
                        cache_factory=lambda: self.application_session.cache, owns_cache=False,
                        initial_covers=self.grid._front_covers.snapshot(),
                        on_closed=self._artwork_review_closed,
                        on_covers_changed=self.grid.set_front_covers)
                else:
                    records = LibraryGridAdapter(source).load()
                    self._scoped_source(source)
                    viewer = PersistentArtworkReviewPanel(records,
                        cache_factory=lambda: open_live_artwork(self._generated_placement, create=True),
                        on_closed=self._artwork_review_closed,
                        on_covers_changed=self.grid.set_front_covers)
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                self._notice(f"Generated artwork review refused: {exc}")
                return False
            self._artwork_review_window = viewer
            self._show_page(viewer, "Artwork")
            return True
        prompt = ("Review local front-cover images in a separate read-only library snapshot. "
                  "Only a disposable cache changes; all assignments are discarded when the "
                  "window closes or the connected library reloads. No save back or online lookup.")
        if self._generated_placement is not None:
            prompt = ("Review a fixed generated library snapshot using a cache on the selected runtime drive. "
                      "Closing removes only the exact owned cache when safe; unknown evidence is retained. "
                      "No save back or online lookup.")
        answer = QMessageBox.question(
            self, "Open Temporary Artwork Review?", prompt + "\n\nContinue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if (answer != QMessageBox.StandardButton.Yes or self.library_path is None
                or self.library_path.resolve() != source or self._artwork_review_window is not None):
            return False
        from .artwork_review import DisposableArtworkReviewPanel
        try:
            self._scoped_source(source)
            records = LibraryGridAdapter(source).load()
            self._scoped_source(source)
            kwargs = ({} if self._generated_placement is None else
                      {"runtime_run": self._generated_placement.run, "development_mode": True})
            viewer = DisposableArtworkReviewPanel(records, on_closed=self._artwork_review_closed, **kwargs)
        except Exception as exc:
            self.connection_status.setText(f"Could not open temporary artwork review: {exc}")
            return False
        self._artwork_review_window = viewer
        self._show_page(viewer, "Artwork")
        return True

    def _queue_missing_artwork(self, records, *, retry_revision=False, loaded=None):
        from .local_artwork_cache import _versions
        session = self.application_session
        if not session.artwork_enabled or session.profile_restart_required:
            return
        try:
            # The GUI cache load verifies and decodes covers. Only missing
            # versions are eligible; existing ledger rows prevent repeat work.
            if loaded is None:
                loaded = session.cache.load(records)
            missing = set(_versions(records)) - set(loaded.images)
            session.queue_artwork(sorted(missing), retry_revision=retry_revision)
            if session.artwork_retry_issue:
                self._notice(session.artwork_retry_issue)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            self._notice(f"Automatic artwork unavailable: {exc}")

    def _refresh_live_artwork(self, records):
        from .generated_live_artwork import open_live_artwork
        try:
            if self.application_session is not None:
                loaded = self.application_session.cache.load(records)
                if self._artwork_review_window is not None:
                    self._artwork_review_window.set_games(records, loaded=loaded)
                else:
                    self.grid.set_front_covers(loaded.images)
                return loaded
            elif self._artwork_review_window is not None:
                self._artwork_review_window.set_games(records)
            else:
                cache = open_live_artwork(self._generated_placement)
                if cache is not None:
                    try:
                        loaded = cache.load(records)
                        self.grid.set_front_covers(loaded.images)
                    finally:
                        cache.close()
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            self.grid.set_front_covers(None)
            self._notice(f"Artwork unavailable; original store retained: {exc}")

    def _artwork_review_closed(self, viewer):
        if self._artwork_review_window is viewer:
            self._artwork_review_window = None
        retained = getattr(viewer.cache, "retained_directory", None)
        if retained is not None:
            self.retained_scoped_artwork.append(retained)
            self.connection_status.setText(f"Scoped artwork evidence retained; cleanup refused: {retained}")
            print(f"Retained scoped artwork evidence: {retained}", flush=True)

    def _close_artwork_review(self):
        if self._artwork_review_window is not None:
            self._close_page(self._artwork_review_window)

    def create_development_library(self) -> bool:
        """Explicitly create a blank development database, never overwrite one."""
        if self._generated_placement is not None:
            try:
                target = self._generated_placement.create_sample(confirmed=True)
            except Exception as exc:
                self.connection_status.setText(f"Could not create generated library: {exc}")
                return False
            if not self.open_database(target):
                return False
            if self.workspace_tabs is not None:
                from .generated_reviewed_library import publish_reviewed_placement, remember_active_library
                try:
                    receipt = publish_reviewed_placement(self._generated_placement)
                    remember_active_library(self._generated_placement, receipt)
                except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                    self.connection_status.setText(f"Library created; automatic reopen unavailable: {exc}")
            return True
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

    def open_title_review(self) -> bool:
        """Show the existing editor in inspection mode, never permitting writes.

        The standalone development editor remains the only writable editor
        launcher. A database named "development" is not permission to edit.
        """
        if self.library_path is None or not self.library_path.is_file():
            return False
        try:
            self._scoped_source(self.library_path)
        except (ValueError, OSError) as exc:
            self.connection_status.setText(f"Title review refused: {exc}")
            return False
        if self._title_review_window is not None:
            self._show_page(self._title_review_window, "Titles")
            return True

        if self.application_session is not None:
            from .application_title_editor import ApplicationTitleEditorPanel
            try:
                viewer = ApplicationTitleEditorPanel(self.application_session.layout,
                    on_changed=self.refresh, session=self.application_session,
                    on_manual_changed=lambda gid:self._manual_changed(gid,from_editor=True),
                    application_storage=self._manual_storage())
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                self._notice(f"Title editor refused: {exc}")
                return False
            self._title_review_window = viewer
            self._show_page(viewer, "Title Editor")
            return True
        from .editor_view import TitleEditorPanel
        try:
            viewer = TitleEditorPanel(
                self.library_path,
                self.development_path.parent / "title_review_backups",
                development_mode=False,
                on_sandbox_requested=self.open_title_edit_sandbox,
                **({} if self._generated_placement is None else {"storage_context": self._generated_placement}),
            )
        except Exception as exc:
            self.connection_status.setText(
                f"Could not open read-only title review: {exc}"
            )
            return False
        self._title_review_window = viewer
        self._show_page(viewer, "Titles")
        return True

    def open_title_edit_sandbox(self) -> bool:
        """Opt into editing a *temporary copy*, never the connected SQLite file."""
        if (self.library_path is None or not self.library_path.is_file() or
                (self._import_dialog is not None and not self.live_workspace)):
            self._notice("Close the spreadsheet preview before editing titles.")
            return False
        try:
            self._scoped_source(self.library_path)
        except (ValueError, OSError) as exc:
            self.connection_status.setText(f"Title sandbox refused: {exc}")
            return False
        if self._sandbox_editor is not None:
            self._show_page(self._sandbox_editor, "Title Editor" if self.live_workspace else "Temporary Title Editor")
            return True

        source = self.library_path.resolve()
        choice = QMessageBox.StandardButton.Yes if self.live_workspace else QMessageBox.question(
            self,
            "Open Temporary Title Editor?",
            "This opens an editable temporary copy of the connected library.\n\n"
            f"Source (read-only): {source}\n\n"
            "Renames and decisions made in the sandbox DO NOT affect the original "
            "library. There is no Save Back action.\n"
            + ("Scoped generated title editing and recovery are permitted. "
               "Closing removes only the exact tracked files when safe; unfamiliar evidence is retained.\n\n"
               if self._generated_placement is not None else
               "The sandbox and its temporary backups are discarded when the window closes.\n\n")
            + "Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if choice != QMessageBox.StandardButton.Yes:
            return False

        from .editor_sandbox import DisposableTitleEditorPanel
        try:
            self._scoped_source(source)
            viewer = self._new_title_editor(source)
        except Exception as exc:
            self.connection_status.setText(
                f"Could not open disposable Title Editor: {exc}"
            )
            return False
        self._sandbox_editor = viewer
        self._live_editor_base = self._generated_placement if self.live_workspace else None
        self._show_page(viewer, "Title Editor" if self.live_workspace else "Temporary Title Editor")
        return True

    def _new_title_editor(self, source):
        from .editor_sandbox import DisposableTitleEditorPanel
        return DisposableTitleEditorPanel(source, on_closed=self._sandbox_closed,
            compact_workspace=self.workspace_tabs is not None,
            **({} if self._generated_placement is None else {
                "generated_placement": self._generated_placement,
                "on_save_reviewed": self.save_generated_title_copy if self.workspace_tabs is not None and not self.live_workspace else None,
                "on_live_commit": self._publish_live_title if self.live_workspace else None}))

    def _notice(self, message):
        self.connection_status.setText(message)
        self.connection_status.setToolTip(message)
        window = self.window()
        if hasattr(window, "statusBar"):
            window.statusBar().showMessage(message, 8000)

    def _require_live_generation(self, base):
        from .generated_reviewed_library import reopen_active_library
        current = self._generated_placement
        if base is None or current is None or (base.path, base._digest) != (current.path, current._digest):
            raise ValueError("The active library changed. Reopen this review against the latest library.")
        active = reopen_active_library(current)
        if active is None or (active[0].path, active[0]._digest) != (current.path, current._digest):
            raise ValueError("The active library changed in another workspace. Reopen the latest library.")
        return True

    def _publish_live_title(self, editor):
        from .generated_reviewed_library import save_reviewed_library, remember_active_library
        if editor is not self._sandbox_editor:
            return False
        try:
            base = self._live_editor_base
            self._require_live_generation(base)
            placement, receipt = save_reviewed_library(editor._scoped_storage, confirmed=True)
            remember_active_library(placement, receipt, expected_current=(base.path, base._digest))
            self._generated_placement = placement
            self.development_path = placement.path
            self._live_editor_base = placement
            if not self.open_database(placement.path):
                raise ValueError("Published library; display refresh refused.")
            self._notice("Confirmed title changes saved to the active library.")
            return True
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            self._notice(f"Live title publication refused: {exc}")
            return False

    def _activate_generated_copy(self, placement):
        # The original generated source remains immutable. No production
        # connection can reach this method through the scoped UI.
        placement.require_library()
        if self.live_workspace:
            editor = self._sandbox_editor
            state = None
            if editor is not None:
                if editor._snapshot_digest() != editor._live_digest:
                    self._notice("Unpublished title edits remain; save or resolve them before switching libraries.")
                    return False
                state = (editor.title_search.text(), editor._game_id(), editor.tabs.currentIndex(),
                         editor.recommendation_search.text(), editor.splitter.sizes(),
                         self.workspace_tabs.currentWidget())
                self._close_sandbox()
            self._generated_placement = placement
            self.development_path = placement.path
            if not self.open_database(placement.path):
                return False
            if state is not None:
                try:
                    viewer = self._new_title_editor(placement.path)
                    self._sandbox_editor = viewer
                    self._live_editor_base = placement
                    self._show_page(viewer, "Title Editor")
                    viewer.title_search.setText(state[0])
                    viewer.refresh(selected_id=state[1])
                    viewer.tabs.setCurrentIndex(state[2])
                    viewer.recommendation_search.setText(state[3])
                    viewer.splitter.setSizes(state[4])
                    if self.workspace_tabs.indexOf(state[5]) >= 0:
                        self.workspace_tabs.setCurrentWidget(state[5])
                except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                    self._notice(f"Library saved; reopen Title Editor to refresh its view: {exc}")
            return True
        self._close_sandbox()
        self._close_title_review()
        self._close_artwork_review()
        self._close_preservation_details()
        self._close_packages()
        self._generated_placement = placement
        self.development_path = placement.path
        return self.open_database(placement.path)

    @staticmethod
    def _acquisition_evidence(jobs):
        return {job.job_id: (
                frozenset([job.version_id]+[m["version_id"] for m in
                    (job.request.get("package") or {}).get("members",())]),
                job.receipts.get("extract"),job.receipts.get("artwork"),
                (job.stage,job.state,job.attempts) if job.stage=="extract" or "package" in job.request else None)
                for job in jobs}

    @staticmethod
    def _artwork_evidence(jobs):
        return {job.job_id: (job.version_id, job.attempts)
                for job in jobs if job.state == "complete"}

    def _poll_application_acquisition(self):
        session = self.application_session
        if session is None:
            return
        try:
            jobs = session.pipeline.jobs()
            # Observe durable receipt changes and extraction transitions, including
            # partial package registrations whose handler subsequently fails.
            evidence = self._acquisition_evidence(jobs)
            if evidence != self._last_acquisition_evidence:
                previous=self._last_acquisition_evidence
                if previous is None:
                    records = session.adapter.load()
                    self.grid.replace_preserving_view(records)
                    self._refresh_live_artwork(records)
                    if self.pending_panel is not None:
                        self.pending_panel.reload_plan(records=records)
                else:
                    changed=set()
                    for key in evidence.keys() | previous.keys():
                        old,new=previous.get(key),evidence.get(key)
                        if old!=new:
                            # A fresh download-only job cannot change catalog evidence.
                            if old is None and new[1:]==(None,None,None):
                                continue
                            if old is not None: changed.update(old[0])
                            if new is not None: changed.update(new[0])
                    platforms=self._refresh_acquisition_versions(changed)
                    if self.pending_panel is not None and platforms:
                        self.pending_panel.reload_plan(records=self.grid._filter_records.values(),affected_platforms=platforms)
                self._last_acquisition_evidence = evidence
            artwork_jobs = session.artwork_pipeline.jobs()
            art_evidence = self._artwork_evidence(artwork_jobs)
            viewer = self._artwork_review_window
            if art_evidence != self._last_artwork_evidence:
                if self._last_artwork_evidence is None:
                    # One initial resynchronization covers work completed while the
                    # window was opening. Subsequent ticks are strictly scoped.
                    if viewer is not None:
                        viewer.refresh_covers()
                    else:
                        self.grid.set_front_covers(session.cache.load(session.adapter.load()).images)
                else:
                    changed = {value[0] for key, value in art_evidence.items()
                               if self._last_artwork_evidence.get(key) != value}
                    self._refresh_completed_artwork(changed)
                self._last_artwork_evidence = art_evidence
            if viewer is not None:
                viewer.update_queue_status(artwork_jobs)
            from .package_acquisition import package_progress
            self.grid.set_package_progress(package_progress(jobs))
            downloading = set()
            for job in jobs:
                if job.stage == "download" and job.state == "running":
                    downloading.add(job.version_id)
                    downloading.update(m["version_id"] for m in
                                       (job.request.get("package") or {}).get("members", ()))
            self.grid.set_active_downloads(downloading)
            if self.pending_panel is not None:
                self.pending_panel.refresh(jobs)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            self._notice(f"Acquisition status unavailable: {exc}")

    def _refresh_acquisition_versions(self, version_ids):
        """Only registration/cover evidence for affected logical games is reloaded."""
        session=self.application_session
        seen=set()
        platforms=set()
        for vid in sorted(version_ids):
            if vid in seen:
                continue
            for record in session.adapter.load(version_id=vid):
                gid=record["id"]
                seen.update(v["id"] for v in record["versions"])
                prior=self.grid._filter_records.get(gid)
                loaded=session.cache.load([record])
                if record!=prior:
                    self.grid.replace_game(gid,record,front_covers=loaded.images)
                    if self._artwork_review_window is not None:
                        self._artwork_review_window.replace_game_record(gid,record,loaded.images)
                    platforms.update(v["platform"] for v in record["versions"])
                    platforms.update(v["platform"] for v in (prior or {}).get("versions",()))
                else:
                    ids={v["id"] for v in record["versions"]}
                    self.grid.update_version_covers(ids,loaded.images)
                    if self._artwork_review_window is not None:
                        self._artwork_review_window.grid.update_version_covers(ids,loaded.images)
                if loaded.issues:
                    self._notice("Cached cover review needed: "+"; ".join(loaded.issues))
        self._update_details_button()
        return platforms

    def _refresh_completed_artwork(self, version_ids):
        """Decode newly completed covers only; no full library or cache reload."""
        session = self.application_session
        records = {}
        wanted = set(version_ids)
        seen = set()
        for vid in sorted(wanted):
            if vid in seen:
                continue
            for record in session.adapter.load(version_id=vid):
                versions = [v for v in record.get("versions", ()) if v["id"] in wanted]
                if versions:
                    records[record["id"]] = dict(record, versions=versions)
                    seen.update(v["id"] for v in versions)
        if not records:
            return
        loaded = session.cache.load(records.values())
        self.grid.update_version_covers(wanted, loaded.images)
        if self._artwork_review_window is not None:
            self._artwork_review_window.grid.update_version_covers(wanted, loaded.images)
        if loaded.issues:
            self._notice("Cached cover review needed: " + "; ".join(loaded.issues))

    def _existing_archive_changed(self):
        records=self.application_session.adapter.load()
        self.grid.replace_preserving_view(records)
        self._refresh_live_artwork(records)
        if self.pending_panel is not None:
            self.pending_panel.reload_plan()

    def open_legacy_cleanup(self):
        if self.application_session is None:return False
        from .legacy_cleanup_panel import LegacyCleanupPanel
        if self.legacy_cleanup_panel is None:
            self.legacy_cleanup_panel=LegacyCleanupPanel(self.application_session,self._existing_archive_changed)
        self._show_page(self.legacy_cleanup_panel,"Legacy Cleanup")
        return True

    def _close_legacy_cleanup(self):
        if self.legacy_cleanup_panel is None:return True
        if not self._close_page(self.legacy_cleanup_panel):return False
        self.legacy_cleanup_panel.deleteLater()
        self.legacy_cleanup_panel=None
        return True

    def open_help(self):
        if self.application_session is None:return False
        from .help_panel import HelpPanel
        label=self.workspace_tabs.tabText(self.workspace_tabs.currentIndex()) if self.workspace_tabs is not None else "Library"
        if self.help_panel is None:self.help_panel=HelpPanel()
        self.help_panel.select_context(label)
        self._show_page(self.help_panel,"Help")
        return True

    def open_retained_cleanup(self):
        if self.application_session is None:return False
        from .migrated_source_cleanup_panel import MigratedSourceCleanupPanel
        if self.retained_cleanup_panel is None:self.retained_cleanup_panel=MigratedSourceCleanupPanel(self.application_session)
        self._show_page(self.retained_cleanup_panel,"Review Retained Originals")
        return True

    def _close_retained_cleanup(self):
        if self.retained_cleanup_panel is None:return True
        if not self._close_page(self.retained_cleanup_panel):return False
        self.retained_cleanup_panel.deleteLater()
        self.retained_cleanup_panel=None
        return True

    def open_library_sync(self):
        if self.application_session is None:
            return False
        from ..library_sync_ui import LibrarySyncPanel
        if self.library_sync_panel is None:
            self.library_sync_panel = LibrarySyncPanel(self.application_session)
        self._show_page(self.library_sync_panel, "Retrieve Library")
        return True

    def open_portable_creation(self):
        if self.application_session is None or self.application_session.layout.mode != "standard":
            return False
        from ..portable_creation import PortableCreationPanel
        if self.portable_creation_panel is None:
            self.portable_creation_panel = PortableCreationPanel(self.application_session)
        self._show_page(self.portable_creation_panel, "Create Portable GAM")
        return True

    def open_media_setup(self):
        if self.application_session is None:return False
        from .media_setup_panel import MediaSetupPanel
        if self.media_setup_panel is None:self.media_setup_panel=MediaSetupPanel(self.application_session)
        self._show_page(self.media_setup_panel,"Prepare Console Media")
        return True

    def _close_media_setup(self):
        if self.media_setup_panel is None:return True
        if not self._close_page(self.media_setup_panel):return False
        self.media_setup_panel.deleteLater()
        self.media_setup_panel=None
        return True

    def open_conversion(self):
        if self.application_session is None:return False
        from .conversion_panel import ConversionPanel
        if self.conversion_panel is None:self.conversion_panel=ConversionPanel(self.application_session)
        self._show_page(self.conversion_panel,"Convert Verified Archive")
        return True

    def _close_conversion(self):
        if self.conversion_panel is None:return True
        if not self._close_page(self.conversion_panel):return False
        self.conversion_panel.deleteLater()
        self.conversion_panel=None
        return True

    def open_archive_migration(self):
        if self.application_session is None:
            return False
        from .archive_migration_panel import ArchiveMigrationPanel
        if self.archive_migration_panel is None:
            self.archive_migration_panel=ArchiveMigrationPanel(self.application_session,self._existing_archive_changed)
        self._show_page(self.archive_migration_panel,"Move Game Collection")
        return True

    def _close_archive_migration(self):
        if self.archive_migration_panel is None:return True
        if not self._close_page(self.archive_migration_panel):return False
        self.archive_migration_panel.deleteLater()
        self.archive_migration_panel=None
        return True

    def open_existing_archive(self):
        if self.application_session is None:
            return False
        from .existing_archive_panel import ExistingArchivePanel
        if self.existing_archive_panel is None:
            self.existing_archive_panel=ExistingArchivePanel(self.application_session,self._existing_archive_changed)
        self._show_page(self.existing_archive_panel,"Existing Archives")
        return True

    def _close_existing_archive(self):
        if self.existing_archive_panel is None:return True
        if not self._close_page(self.existing_archive_panel):return False
        self.existing_archive_panel.deleteLater()
        self.existing_archive_panel=None
        return True

    def open_tool_discovery(self):
        if self.application_session is None:
            return False
        from .tool_discovery_panel import ToolDiscoveryPanel
        try:
            if self.tool_discovery_panel is None:
                self.tool_discovery_panel = ToolDiscoveryPanel(self.application_session.layout)
            self._show_page(self.tool_discovery_panel, "Tool Discovery")
            return True
        except (OSError, ValueError, RuntimeError) as exc:
            self._notice(f"Tool discovery unavailable: {exc}")
            return False

    def _close_tool_discovery(self):
        if self.tool_discovery_panel is None:
            return True
        if not self._close_page(self.tool_discovery_panel):
            return False
        self.tool_discovery_panel.deleteLater()
        self.tool_discovery_panel = None
        return True

    def open_pending_acquisition(self):
        if self.application_session is not None:
            from .application_acquisition_panel import ApplicationAcquisitionPanel
            try:
                if self.pending_panel is None:
                    self.pending_panel = ApplicationAcquisitionPanel(self.application_session)
                else:
                    self.pending_panel.reload_plan()
                self._show_page(self.pending_panel, "Acquisition")
                return True
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                self._notice(f"Acquisition preparation refused: {exc}")
                return False
        if self._generated_placement is None or self.library_path is None:
            return False
        from .pending_acquisition_panel import PendingAcquisitionPanel
        try:
            self._scoped_source(self.library_path)
            if self.pending_panel is None:
                self.pending_panel = PendingAcquisitionPanel(self._generated_placement)
            self._show_page(self.pending_panel, "Pending Acquisition")
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            self.connection_status.setText(f"Pending preparation refused: {exc}")
            return False
        return True

    def accept_saved_import(self, placement, receipt, *, base=None):
        if self.live_workspace:
            from .generated_reviewed_library import remember_active_library
            base = base if base is not None else self._generated_placement
            try:
                self._require_live_generation(base)
                if self._sandbox_editor is not None and self._sandbox_editor._snapshot_digest() != self._sandbox_editor._live_digest:
                    raise ValueError("Unpublished title edits remain; saved import retained separately.")
                remember_active_library(placement, receipt, expected_current=(base.path, base._digest))
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                self._notice(f"Import result retained but not activated: {exc}")
                return False
        if not self._activate_generated_copy(placement):
            return False
        # Pending rows derive directly from the saved database's exact preferred versions.
        if self.open_pending_acquisition() and self.workspace_tabs is not None:
            self.workspace_tabs.setCurrentWidget(self.workspace_tabs.primary)
        from .generated_reviewed_library import remember_active_library
        try:
            if not self.live_workspace:
                remember_active_library(placement, receipt)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            self.connection_status.setText(f"Import saved; automatic reopen unavailable: {exc}")
            self.connection_status.setToolTip(str(receipt))
            return False
        self.connection_status.setText("Import saved. Pending acquisition list prepared.")
        self.connection_status.setToolTip(str(receipt))
        return True

    def save_generated_title_copy(self):
        editor = self._sandbox_editor
        if (self._generated_placement is None or editor is None or self._import_dialog is not None
                or editor._scoped_storage is None):
            return False
        choice = QMessageBox.question(self, "Save Reviewed Test Library?",
            "Save the current reviewed edits as a new verified, persistent generated library. "
            "The original and every real archive remain unchanged. The new copy opens in the main Library. "
            "You can reopen it later with its saved receipt. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        if choice != QMessageBox.StandardButton.Yes:
            return False
        from .generated_reviewed_library import save_reviewed_library, remember_active_library
        try:
            placement, receipt = save_reviewed_library(editor._scoped_storage, confirmed=True)
            if not self._activate_generated_copy(placement):
                raise ValueError("Saved copy created; main library could not display it.")
            remember_active_library(placement, receipt)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            self.connection_status.setText(f"Save reviewed test library refused: {exc}")
            return False
        self.connection_status.setText("Saved test library — edits retained and automatically reopened next time.")
        self.connection_status.setToolTip(str(receipt))
        QMessageBox.information(self, "Test Library Saved", f"Saved. The same library will reopen on the next generated-library launch.\nReceipt: {receipt}")
        return True

    def open_saved_test_library(self):
        if self._generated_placement is None or (not self.live_workspace and (
                self._import_dialog is not None or self._sandbox_editor is not None)):
            self._notice("Open saved library unavailable for the current state.")
            return False
        path, _ = QFileDialog.getOpenFileName(self, "Open Saved Test Library",
            str(self._generated_placement.run.runtime.checked_path("work")), "Reviewed Library (reviewed-library.json)")
        if not path:
            return False
        from .generated_reviewed_library import reopen_reviewed_library, remember_active_library
        try:
            placement = reopen_reviewed_library(path, self._generated_placement, confirmed=True)
            if not self._activate_generated_copy(placement):
                return False
            if self.workspace_tabs is not None:
                remember_active_library(placement, path)
            return True
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            self.connection_status.setText(f"Reopen reviewed test library refused: {exc}")
            return False

    def _sandbox_closed(self, viewer):
        if self._sandbox_editor is viewer:
            self._sandbox_editor = None
            self._live_editor_base = None
        retained = getattr(viewer, "retained_scoped_directory", None)
        if retained is not None:
            self.retained_scoped_titles.append(retained)
            self.connection_status.setText(f"Scoped title evidence retained; cleanup refused: {retained}")

    def _close_sandbox(self):
        if self._sandbox_editor is not None:
            self._close_page(self._sandbox_editor)

    def closeEvent(self, event):
        if not self._close_retained_cleanup() or not self._close_media_setup() or not self._close_conversion() or not self._close_legacy_cleanup() or not self._close_archive_migration() or not self._close_existing_archive() or not self._close_tool_discovery():
            event.ignore()
            return
        self._close_preservation_details()
        self._close_artwork_review()
        self._close_sandbox()
        self._close_scoped_import_review()
        if self._title_review_window is not None:
            self._close_title_review()
        self._close_packages()
        super().closeEvent(event)

    def _manage_collection(self,operation,cid):
        from PySide6.QtWidgets import QInputDialog,QMessageBox
        from .collection_management import preview_collection_change,execute_collection_change
        try:
            storage=self._manual_storage()
            plan=preview_collection_change(storage,cid)
            if operation=="rename":
                name,accepted=QInputDialog.getText(self,"Rename Collection","Collection name:",text=plan.old_name)
                if not accepted:
                    return False
                plan=preview_collection_change(storage,cid,new_name=name)
                if not plan.changed:
                    return False
                message=f"Rename {plan.old_name} to {plan.new_name}?"
            elif operation=="delete":
                message=f"Delete {plan.old_name}?\n\nUnassign {len(plan.members)} games. No games, game files, artwork or other collections will be deleted."
            else:
                raise ValueError("Unknown collection operation")
            if QMessageBox.question(self,"Confirm collection change",message,
                    QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:
                return False
            if not execute_collection_change(storage,plan,confirmed=True):
                return False
        except (ValueError,RuntimeError,OSError,sqlite3.Error) as exc:
            QMessageBox.warning(self,"Collection change refused",str(exc))
            return False
        # Adjust applied names before refreshing the affected membership rows.
        buttons=[self.grid.filters]
        if self._title_review_window is not None:
            buttons.append(self._title_review_window.filters)
        for button in buttons:
            choices=button.selected.get("Collections",set())
            old=plan.old_name
            if old in choices:
                choices.remove(old)
                if plan.new_name is not None:
                    choices.add(plan.new_name)
                button._update_label()
        if plan.members:
            # Collection-wide operation: apply one snapshot, not one full refresh per member.
            self.refresh()
            if self._title_review_window is not None:
                self._title_review_window.refresh()
        elif self._packages_window is not None:
            self._packages_window.refresh()
        return True

    def open_saved_collections(self) -> bool:
        """Inspect saved collection relationships without database writes."""
        if self.library_path is None or not self.library_path.is_file():
            return False
        from .package_tree_view import PackageTreeWindow
        try:
            source = self._scoped_source(self.library_path)
            if self.workspace_tabs is not None and self._packages_window is not None:
                self._show_page(self._packages_window, "Collections")
                return True
            if self._generated_placement is not None and self._packages_window is not None:
                self._close_packages()
            self._packages_window = PackageTreeWindow(source, include_personal=self.application_session is not None,
                manage_personal=self._manage_collection if self.application_session is not None else None, **(
                {} if self._generated_placement is None else {"generated_placement": self._generated_placement}))
        except Exception as exc:
            self.connection_status.setText(f"Collection review refused: {exc}")
            return False
        self._show_page(self._packages_window, "Collections")
        return True

    def open_spreadsheet_import(self) -> bool:
        """Open a review window only for the explicit development database."""
        if self._generated_placement is not None:
            return self._open_scoped_import_review()
        if (self.library_path is None or not self.library_path.is_file() or
                self.library_path.resolve() != self.development_path.resolve()):
            return False
        if self._import_dialog is not None:
            self._show_page(self._import_dialog, "Spreadsheet Import")
            return True
        try:
            if self.application_session is not None:
                from uuid import uuid4
                self._scoped_source(self.library_path)
                backups = self.development_path.parent / f"import-backup-{uuid4().hex}"
                self._import_dialog = DevelopmentLibraryImportDialog(
                    self.development_path, backups, self, on_imported=self._after_import,
                    application_layout=self.application_session.layout)
            else:
                self._import_dialog = DevelopmentLibraryImportDialog(
                    self.development_path, self.development_path.parent / "import_backups",
                    self, on_imported=self._after_import)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            self._notice(f"Spreadsheet import refused: {exc}")
            return False
        self._import_dialog.finished.connect(self._finish_import_dialog)
        self.open_button.setEnabled(False)
        self.create_button.setEnabled(False)
        self.import_button.setEnabled(self.application_session is not None)
        self._show_page(self._import_dialog, "Spreadsheet Import")
        return True

    def _open_scoped_import_review(self):
        if self.library_path is None or (self._sandbox_editor is not None and not self.live_workspace):
            self._notice("Save or close the temporary Title Editor before importing.")
            return False
        try:
            self._scoped_source(self.library_path)
            if self._import_dialog is not None:
                self._show_page(self._import_dialog, "Spreadsheet Preview")
                return True
            from .generated_import_review import ScopedImportReviewDialog
            dialog = ScopedImportReviewDialog(self._generated_placement, self,
                on_saved=((lambda p, r, base=self._generated_placement: self.accept_saved_import(p, r, base=base))
                          if self.live_workspace else self.accept_saved_import if self.workspace_tabs is not None else None),
                validate_current=self._require_live_generation if self.live_workspace else None)
        except (OSError, ValueError, PermissionError, RuntimeError) as exc:
            self.connection_status.setText(f"Scoped spreadsheet preview refused: {exc}")
            return False
        self._import_dialog = dialog
        dialog.finished.connect(self._finish_scoped_import_review)
        self.import_button.setEnabled(self.live_workspace)
        self._show_page(dialog, "Spreadsheet Preview")
        return True

    def _finish_scoped_import_review(self, _result):
        dialog = self._import_dialog
        self._import_dialog = None
        if dialog is not None:
            self.retained_scoped_imports.extend(dialog.retained_executions)
            retained = dialog.storage.retained_directory
            if retained is not None:
                self.retained_scoped_imports.append(retained)
                self.connection_status.setText(f"Scoped import review evidence retained: {retained}")
            dialog.deleteLater()
        self.open_button.setEnabled(False)
        try:
            self._scoped_source(self.library_path)
            valid = self.library_path is not None
        except (OSError, ValueError):
            valid = False
        self.import_button.setEnabled(valid)
        self._refresh_generated_import_recovery_notice()

    def _close_scoped_import_review(self):
        if (self._generated_placement is not None or self.application_session is not None) and self._import_dialog is not None:
            self._import_dialog.reject()

    def _after_import(self):
        """Refresh the same development library after an approved transaction."""
        if (self.library_path is not None and
                self.library_path.resolve() == self.development_path.resolve()):
            self.refresh()
            if self.application_session is not None:
                if self._title_review_window is not None:
                    self._title_review_window.refresh()
                from ..core.tool_discovery_record import read_record
                try:
                    saved, _ = read_record(self.application_session.layout)
                except (OSError, ValueError, TypeError):
                    saved = True
                if saved is None:
                    self._notice("Library imported. Optional setup: Library menu > Discover Existing Tools.")

    def _finish_import_dialog(self, _result):
        dialog = self._import_dialog
        self._import_dialog = None
        if self.application_session is not None and dialog is not None:
            dialog.deleteLater()
        self.open_button.setEnabled(self.application_session is None)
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

