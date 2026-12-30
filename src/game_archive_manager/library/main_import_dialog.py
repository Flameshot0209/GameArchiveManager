"""Explicit, development-library-only dialog embedding the tested import workflow.

The caller provides an already-created SQLite development library. Opening the
reviewer makes no changes. The existing execution bridge is the only importer,
and its final confirmation and backup requirements remain in force.
"""
from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from .import_workflow_view import ExecutableImportReviewPanel


class DevelopmentLibraryImportDialog(QDialog):
    """Host a full import review without inventing or initializing a library."""

    def __init__(self, database_path, backup_directory, parent=None, *, on_imported=None, application_layout=None):
        super().__init__(parent)
        self.database_path = Path(database_path)
        self.backup_directory = Path(backup_directory)
        if not self.database_path.is_file():
            raise FileNotFoundError(f"Development library does not exist: {self.database_path}")

        guard = None
        if application_layout is not None:
            from .application_import_storage import ApplicationImportStorage
            guard = ApplicationImportStorage(application_layout, self.database_path, self.backup_directory)
        self.setObjectName("developmentLibraryImportDialog")
        self.setWindowTitle("Game Archive Manager — Import into Development Library")
        self.resize(1220, 830)
        self.setMinimumSize(820, 620)
        if guard is not None:
            self.setWindowTitle("Game Archive Manager - Import Spreadsheet")
            self.setMinimumSize(0, 0)
        # Retain QDialog semantics while exposing the native Windows window buttons.
        self.setWindowFlag(Qt.WindowType.WindowMinimizeButtonHint, True)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(6)

        self.destination_label = QLabel(
            f"DEVELOPMENT LIBRARY ONLY — {self.database_path.resolve()}\n"
            "No source spreadsheet or game file is modified. "
            "Every row must be reviewed; committing requires an explicit confirmation."
        )
        if guard is not None:
            self.destination_label.setText("Import into the active library. Review proposed rows, then confirm.")
        self.destination_label.setObjectName("developmentImportDestination")
        self.destination_label.setWordWrap(True)
        layout.addWidget(self.destination_label)

        self.review = ExecutableImportReviewPanel(
            self.database_path, self.backup_directory, self,
            on_imported=on_imported, hosted_footer=True,
            auto_review_on_load=True, validate_target=guard.prepare if guard else None,
        )
        self.review.setObjectName("embeddedImportReview")
        layout.addWidget(self.review, 1)

        # One bottom footer: status on the left, both actions on the right.
        bottom = QHBoxLayout()
        bottom.setSpacing(8)
        bottom.addWidget(self.review.execution_status, 1)
        bottom.addWidget(self.review.execute_button)
        self.close_button = QPushButton("Close Import Review")
        self.close_button.setObjectName("closeImportReview")
        self.close_button.clicked.connect(self.reject)
        bottom.addWidget(self.close_button)
        layout.addLayout(bottom)
        if guard is not None:
            from .workspace_tabs import compact_button
            compact_button(self.review.execute_button)
            compact_button(self.close_button)

        self.setStyleSheet("""
            QDialog#developmentLibraryImportDialog { background: #151e2a; }
            QLabel#developmentImportDestination {
                font-family: 'Segoe UI'; font-size: 12px;
                color: #ffc369; background: #243044;
                border: 1px solid #475876; border-radius: 5px; padding: 8px;
            }
            QPushButton#closeImportReview {
                font-family: 'Segoe UI'; color: #e9f2ff;
                background: #263c58; border: 1px solid #43648a;
                border-radius: 6px; padding: 7px 16px;
            }
            QPushButton#closeImportReview:hover { background: #315783; }
            QLabel#executionStatus { color: #afc7de; font-size: 12px; }
            QPushButton#executeApprovedImport {
                font-family: 'Segoe UI'; color: #ffffff; background: #1654a2;
                border: 1px solid #2374d4; border-radius: 6px; padding: 7px 16px;
            }
            QPushButton#executeApprovedImport:hover { background: #1966c1; }
            QPushButton#executeApprovedImport:disabled { color: #8291a5; background: #202b3b; }
        """)
