"""Independent PySide6 spreadsheet import review panel (PREVIEW ONLY).

This widget cannot call execute_import and does not modify any SQLite or game
archive data. Build/test on its own before connecting it to the main window.
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QModelIndex, QSortFilterProxyModel, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QFileDialog, QHBoxLayout, QHeaderView, QInputDialog,
    QLabel, QLineEdit, QMessageBox, QPushButton, QSplitter, QTableView, QTextEdit,
    QVBoxLayout, QWidget,
)

from .import_mapping import PreparedImport, prepare_import
from .import_review_model import ImportReviewSession
from .grid_theme import ColorPillDelegate


HEADERS = ("Source Row", "Game / Package", "Console", "Archived", "Mapping", "Your Decision")
COLOR_GOOD = QColor("#37db9b")
COLOR_WARNING = QColor("#ffbf58")
COLOR_ERROR = QColor("#fc9292")
COLOR_NORMAL = QColor("#e8effb")


class ImportReviewTableModel(QAbstractTableModel):
    """Virtualized presentation of import proposals, including selected decisions."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.session: ImportReviewSession | None = None
        self._show_auto_review = False
        self._auto_review_labels: dict[int, str] = {}
        self._title_suggestions: dict[int, str] = {}
        self._approved_display_titles: dict[int, str] = {}

    def enable_auto_review_column(self) -> None:
        if self._show_auto_review:
            return
        self.beginResetModel()
        self._show_auto_review = True
        self.endResetModel()

    def set_auto_review_labels(self, labels: dict[int, str]) -> None:
        self._auto_review_labels = dict(labels)
        if self.session and self.rowCount():
            self.dataChanged.emit(self.index(0, 6), self.index(self.rowCount()-1, 6))

    def set_title_suggestions(self, suggestions: dict[int, str]) -> None:
        self._title_suggestions = dict(suggestions)
        if self.session and self.rowCount():
            self.dataChanged.emit(self.index(0, 0),
                                  self.index(self.rowCount() - 1, self.columnCount() - 1))

    def set_approved_display_titles(self, titles: dict[int, str]) -> None:
        self._approved_display_titles = dict(titles)
        if self.session and self.rowCount():
            self.dataChanged.emit(self.index(0, 1), self.index(self.rowCount()-1, 1))

    def set_session(self, session: ImportReviewSession | None) -> None:
        self.beginResetModel()
        self.session = session
        self._auto_review_labels.clear()
        self._title_suggestions.clear()
        self._approved_display_titles.clear()
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() or self.session is None else len(self.session.plan.rows)

    def columnCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(HEADERS) + int(self._show_auto_review)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            if section == len(HEADERS) and self._show_auto_review:
                return "Auto Review"
            return HEADERS[section] if 0 <= section < len(HEADERS) else None
        return super().headerData(section, orientation, role)

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or self.session is None:
            return None
        row = self.session.plan.rows[index.row()]
        action = self.session.action_for(row.source_row)
        status = ("Verified" if row.archival_intent == "imported_verified" else
                  "Pending" if row.archival_intent == "pending" else "Needs review")
        fields = (
            str(row.source_row), row.title_or_package or "(Missing title)",
            row.platform or "(Missing console)", status,
            "Ready" if row.resolution == "proposed_new" else "Review required",
            {None: "Not reviewed", "create_game": "Create New Game", "skip": "Skip"}[action],
        )
        if role == Qt.ItemDataRole.BackgroundRole:
            if row.source_row in self._title_suggestions:
                return QColor("#382743")  # subtle purple; selection remains legible
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            if index.column() == 1 and row.source_row in self._approved_display_titles:
                return self._approved_display_titles[row.source_row]
            if index.column() == 6 and self._show_auto_review:
                return self._auto_review_labels.get(row.source_row, "Not scanned")
            return fields[index.column()]
        if role == Qt.ItemDataRole.ToolTipRole:
            from .import_intelligence_rules import legacy_incomplete
            if index.column() == 6 and self._show_auto_review:
                return self._auto_review_labels.get(row.source_row, "Run Auto Review to classify")
            if legacy_incomplete(row.original_status):
                return (f"Original spreadsheet status: {row.original_status}. "
                        "Historical incomplete attempt; imports as Pending. "
                        "No legacy files will be deleted during import.")
            return "\n".join(row.warnings) if row.warnings else ("Imported spreadsheet reports Verified; no file hash has been checked." if row.archival_intent == "imported_verified" else "Clear proposal; requires an explicit decision.")
        if role == Qt.ItemDataRole.ForegroundRole:
            if index.column() == 6 and row.source_row in self._title_suggestions:
                return QColor("#e6bfff")
            if index.column() == 3:
                return COLOR_GOOD if row.archival_intent == "imported_verified" else (COLOR_WARNING if row.archival_intent == "pending" else COLOR_ERROR)
            if index.column() == 4 and row.resolution != "proposed_new":
                return COLOR_WARNING
            if index.column() == 5:
                return COLOR_GOOD if action == "create_game" else (COLOR_WARNING if action == "skip" else COLOR_NORMAL)
            return COLOR_NORMAL
        return None

    def announce_changed(self, source_row: int) -> None:
        if self.session is None:
            return
        for index, row in enumerate(self.session.plan.rows):
            if row.source_row == source_row:
                self.dataChanged.emit(self.index(index, 5), self.index(index, 5))
                return


class ImportReviewPanel(QWidget):
    """User-driven preview and approval screen. Does not execute imports."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("importReviewPanel")
        self.session: ImportReviewSession | None = None
        self.setMinimumSize(770, 500)
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 18)
        root.setSpacing(10)

        title = QLabel("Spreadsheet Import Review")
        title.setObjectName("reviewHeading")
        root.addWidget(title)
        self.safety = QLabel("PREVIEW ONLY — no games, archives, spreadsheets, or database records will be changed.")
        self.safety.setObjectName("reviewSafety")
        self.safety.setWordWrap(True)
        root.addWidget(self.safety)

        toolbar = QHBoxLayout()
        self.browse_button = QPushButton("Choose CSV / Excel File")
        self.browse_button.setObjectName("chooseImportFile")
        toolbar.addWidget(self.browse_button)
        self.source_label = QLabel("No spreadsheet selected")
        self.source_label.setObjectName("sourceLabel")
        toolbar.addWidget(self.source_label, 1)
        root.addLayout(toolbar)

        self.search = QLineEdit()
        self.search.setObjectName("importReviewSearch")
        self.search.setPlaceholderText("Find a game, console, or source row...")
        self.search.setClearButtonEnabled(True)
        root.addWidget(self.search)

        self.model = ImportReviewTableModel(self)
        self.filter = QSortFilterProxyModel(self)
        self.filter.setSourceModel(self.model)
        self.filter.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.filter.setFilterKeyColumn(-1)
        self.table = QTableView()
        self.table.setObjectName("importReviewTable")
        self.table.setModel(self.filter)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        # Standard Windows Ctrl+Click, Shift+Click and Ctrl+A select visible rows.
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setSortingEnabled(False)
        # Keep all spreadsheet columns available as the details pane is widened.
        self.table.setMinimumWidth(360)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self._console_delegate = ColorPillDelegate("console", self.table)
        self._archive_delegate = ColorPillDelegate("archive", self.table)
        self.table.setItemDelegateForColumn(2, self._console_delegate)
        self.table.setItemDelegateForColumn(3, self._archive_delegate)
        headers = self.table.horizontalHeader()
        # Resizable by the user, not forced back to content widths after every change.
        headers.setStretchLastSection(False)
        headers.setMinimumSectionSize(56)
        headers.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        for column, width in enumerate((92, 360, 118, 126, 154, 176)):
            self.table.setColumnWidth(column, width)

        self.details = QTextEdit()
        self.details.setObjectName("reviewDetails")
        self.details.setReadOnly(True)
        self.details.setMinimumHeight(48)
        self.details.setMinimumWidth(210)
        self.details.setLineWrapMode(QTextEdit.LineWrapMode.WidgetWidth)
        self.details.setPlainText("Select a proposed game to see its source details and any import warnings.")

        # Put details beside the spreadsheet; drag the divider to resize either pane.
        # Keep the table's horizontal scrollbar for columns outside the viewport.
        self.review_splitter = QSplitter(Qt.Orientation.Horizontal, self)
        self.review_splitter.setObjectName("importReviewSplitter")
        self.review_splitter.setChildrenCollapsible(False)
        self.review_splitter.setHandleWidth(8)
        self.review_splitter.addWidget(self.table)
        self.review_splitter.addWidget(self.details)
        self.review_splitter.setStretchFactor(0, 3)
        self.review_splitter.setStretchFactor(1, 1)
        self.review_splitter.setSizes([900, 300])
        root.addWidget(self.review_splitter, 1)

        actions = QHBoxLayout()
        self.review_actions = actions
        self.approve_button = QPushButton("Approve as New Game")
        self.approve_button.setObjectName("approveNewGame")
        self.skip_button = QPushButton("Skip Selected Row")
        self.skip_button.setObjectName("skipImportRow")
        self.reset_button = QPushButton("Reset Decision")
        self.reset_button.setObjectName("resetImportDecision")
        for widget in (self.approve_button, self.skip_button, self.reset_button):
            widget.setEnabled(False)
            actions.addWidget(widget)
        actions.addStretch(1)
        self.summary_button = QPushButton("Review Summary")
        self.summary_button.setObjectName("reviewSummary")
        self.summary_button.setEnabled(False)
        actions.addWidget(self.summary_button)
        root.addLayout(actions)
        self.summary_label = QLabel("0 games reviewed")
        self.summary_label.setObjectName("reviewCount")
        root.addWidget(self.summary_label)

        self.browse_button.clicked.connect(self._choose_file)
        self.search.textChanged.connect(self.filter.setFilterFixedString)
        self.table.selectionModel().currentRowChanged.connect(lambda *_: self._refresh_selection())
        self.table.selectionModel().selectionChanged.connect(lambda *_: self._refresh_selection())
        self.approve_button.clicked.connect(self.approve_selected)
        self.skip_button.clicked.connect(self.skip_selected)
        self.reset_button.clicked.connect(self.reset_selected)
        self.summary_button.clicked.connect(self.show_summary)

        self.setStyleSheet("""
            QWidget#importReviewPanel { background: #161e2a; color: #e8f0fc; }
            QLabel { color: #c0d3e8; font-family: 'Segoe UI'; }
            QLabel#reviewHeading { color: white; font-size: 21px; font-weight: 650; }
            QLabel#reviewSafety { color: #ffc369; font-weight: 600; }
            QLabel#reviewCount { color: #9cbbdc; }
            QPushButton { background: #253b58; color: #e8f0fc; padding: 7px 13px;
                          border: 1px solid #41618a; border-radius: 6px; }
            QPushButton:hover { background: #315684; }
            QPushButton:disabled { background: #202b3b; color: #8291a5; }
            QPushButton#approveNewGame { background: #1654a2; }
            QLineEdit, QTextEdit { background: #233247; color: #f0f5ff;
                                  border: 1px solid #3b577d; border-radius: 6px; padding: 7px; }
            QTableView { background: #1b2839; alternate-background-color: #23344b;
                         selection-background-color: #215c9f; color: #edf3ff;
                         gridline-color: #35506b; border: 1px solid #3c5878; }
            QHeaderView::section { background: #2a405d; color: #f0f5ff;
                                   border: none; border-right: 1px solid #3d5879;
                                   font-weight: 600; padding: 8px; }
            QSplitter::handle:horizontal { background: #3e5b7d; border-radius: 3px; }
            QSplitter::handle:horizontal:hover { background: #74a0ce; }
        """)

    def set_plan(self, plan: PreparedImport) -> None:
        self.session = ImportReviewSession(plan)
        self.model.set_session(self.session)
        self.source_label.setText(f"{Path(plan.source_file).name} — {plan.worksheet} ({len(plan.rows)} rows)")
        self.source_label.setToolTip(plan.source_file)
        self.summary_button.setEnabled(True)
        self.table.clearSelection()
        self._refresh_selection()
        self._refresh_summary()

    def load_file(self, path: str | Path, *, platform_fallback: str | None = None) -> None:
        """Read a specifically selected spreadsheet; no database writes."""
        plan = prepare_import(path, platform_fallback=platform_fallback)
        self.set_plan(plan)

    def _choose_file(self):
        selected, _ = QFileDialog.getOpenFileName(
            self, "Inspect Game Checklist", str(Path.home()),
            "Game checklists (*.csv *.xlsx);;CSV files (*.csv);;Excel files (*.xlsx)",
        )
        if not selected:
            return
        try:
            self.load_file(selected)
        except ValueError as exc:
            if "Missing platform column" in str(exc):
                platform, ok = QInputDialog.getText(
                    self, "Console Required", "This spreadsheet has no console column. Enter its console (e.g., PS3):"
                )
                if ok and platform.strip():
                    try:
                        self.load_file(selected, platform_fallback=platform.strip())
                        return
                    except (OSError, ValueError, RuntimeError) as later:
                        QMessageBox.warning(self, "Cannot Preview Spreadsheet", str(later))
                        return
            QMessageBox.warning(self, "Cannot Preview Spreadsheet", str(exc))
        except (OSError, RuntimeError) as exc:
            QMessageBox.warning(self, "Cannot Preview Spreadsheet", str(exc))

    def _selected_row_number(self) -> int | None:
        if self.session is None:
            return None
        selected = self.table.selectionModel().selectedRows()
        # A single-row action must never silently edit the first of several
        # highlighted rows. Bulk title review has its own explicit action.
        if len(selected) > 1:
            return None
        index = selected[0] if selected else self.table.currentIndex()
        if not index.isValid():
            return None
        source = self.filter.mapToSource(index)
        if not source.isValid() or source.row() >= len(self.session.plan.rows):
            return None
        return self.session.plan.rows[source.row()].source_row

    def _refresh_selection(self):
        selected = self.table.selectionModel().selectedRows()
        if len(selected) > 1:
            self.details.setPlainText(
                f"{len(selected)} spreadsheet rows selected.\n"
                "Use the bulk title-suggestion action above the table, "
                "or select a single game to inspect its source details."
            )
            self.approve_button.setEnabled(False)
            self.skip_button.setEnabled(False)
            self.reset_button.setEnabled(False)
            return
        number = self._selected_row_number()
        row = None if number is None or self.session is None else self.session.get_row(number)
        if row is None:
            self.details.setPlainText("Select a game to review its original source and warnings.")
        else:
            warning = "\n".join(f"• {message}" for message in row.warnings) or "No warnings."
            self.details.setPlainText(
                f"Source row {number} · {row.title_or_package}\n"
                f"Console: {row.platform}  |  Source status: {row.original_status or '(blank)'}\n"
                f"{warning}"
            )
        self.approve_button.setEnabled(row is not None and ImportReviewSession.can_create(row))
        self.skip_button.setEnabled(row is not None)
        self.reset_button.setEnabled(row is not None and self.session.action_for(number) is not None)

    def approve_selected(self):
        number = self._selected_row_number()
        if number is not None and self.session is not None:
            try:
                self.session.approve_new(number)
            except ValueError as exc:
                QMessageBox.warning(self, "Approval Blocked", str(exc))
                return
            self.model.announce_changed(number)
            self._refresh_selection()
            self._refresh_summary()

    def skip_selected(self):
        number = self._selected_row_number()
        if number is not None and self.session is not None:
            self.session.skip(number)
            self.model.announce_changed(number)
            self._refresh_selection()
            self._refresh_summary()

    def reset_selected(self):
        number = self._selected_row_number()
        if number is not None and self.session is not None:
            self.session.reset(number)
            self.model.announce_changed(number)
            self._refresh_selection()
            self._refresh_summary()

    def _refresh_summary(self):
        if self.session is None:
            self.summary_label.setText("0 games reviewed")
        else:
            summary = self.session.summary()
            self.summary_label.setText(
                f"{summary.approved_new} approved · {summary.skipped} skipped · "
                f"{summary.unresolved} awaiting review · {summary.flagged} flagged"
            )

    def show_summary(self):
        if self.session is None:
            return
        summary = self.session.summary()
        QMessageBox.information(
            self, "Review Summary — No Import Performed",
            f"Rows: {summary.total}\nApproved as new: {summary.approved_new}\n"
            f"Skipped: {summary.skipped}\nNot yet reviewed: {summary.unresolved}\n"
            f"Rows flagged for review: {summary.flagged}\n\n"
            "These decisions exist only in this preview session. "
            "No changes have been made to the Master Library. "
            "Matching existing games and executing imports will be added later.",
        )

