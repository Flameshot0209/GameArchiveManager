"""Review and confirm recovery of a merge in the current disposable session."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox, QDialog, QHBoxLayout, QLabel, QMessageBox, QPlainTextEdit,
    QPushButton, QVBoxLayout,
)


from .sandbox_record_dialog import application_scope

class SandboxMergeRecoveryDialog(QDialog):
    distinct = False

    def __init__(self, host, database_path):
        super().__init__(host)
        self.host = host
        self.database_path = database_path
        self.preview = None
        self.setWindowTitle("Temporary Sandbox — Undo Distinct-Edition Merge" if self.distinct
                            else "Temporary Sandbox — Undo Logical-Game Merge")
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.resize(850, 600)
        layout = QVBoxLayout(self)
        notice = QLabel(
            "TEMPORARY COPY ONLY — restore original game IDs and version preferences "
            "from a confirmed merge in this session. Later conflicting identity edits "
            "block recovery. Unrelated edits remain. No original library write or "
            "whole-database replacement. Closing the sandbox discards edits and backups."
        )
        if application_scope(host):
            self.setWindowTitle(self.windowTitle().replace("Temporary Sandbox", "Application Library"))
            notice.setText("LIVE APPLICATION LIBRARY - reviewed changes are saved permanently. "
                           "Validated backups remain. No game files are moved or deleted.")
        notice.setWordWrap(True)
        layout.addWidget(notice)
        self.merge = QComboBox()
        self.merge.setObjectName("recoveryMergeAudit")
        self.merge.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.merge.setMinimumContentsLength(35)
        self.merge.addItem("Choose a merge from this session", None)
        choices = (host._session_merge_choices(database_path, distinct=True) if self.distinct
                   else host._session_merge_choices(database_path))
        for aid, label in choices:
            self.merge.addItem(label, aid)
        layout.addWidget(self.merge)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setObjectName("mergeRecoveryDetails")
        layout.addWidget(self.details, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        buttons = QHBoxLayout()
        self.preview_button = QPushButton("Review Recovery")
        self.preview_button.setObjectName("previewMergeRecovery")
        self.execute_button = QPushButton("Confirm Undo Merge...")
        self.execute_button.setObjectName("confirmSandboxMergeRecovery")
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        for widget in (self.preview_button, self.execute_button, close):
            buttons.addWidget(widget)
        layout.addLayout(buttons)
        self.merge.currentIndexChanged.connect(self._invalidate)
        self.preview_button.clicked.connect(self.review_recovery)
        self.execute_button.clicked.connect(self.confirm_recovery)
        self._invalidate()

    def _invalidate(self, *_):
        self.preview = None
        self.execute_button.setEnabled(False)
        self.preview_button.setEnabled(bool(self.merge.currentData()))
        self.details.setPlainText(
            "Choose a merge and review its recovery." if self.merge.count() > 1
            else "No unrecovered merges from this disposable session."
        )
        self.status.setText("No recovery reviewed. No changes made.")

    def review_recovery(self):
        self._invalidate()
        aid = self.merge.currentData()
        if not aid:
            return False
        try:
            review = (self.host._preview_distinct_recovery if self.distinct
                      else self.host._preview_merge_recovery)
            plan = review(self.database_path, aid)
            self.preview = plan
            self.details.setPlainText(plan.as_text())
            self.execute_button.setEnabled(True)
            self.status.setText("Review complete. Confirm only if this is the intended reversal.")
            return True
        except Exception as exc:
            self.status.setText(f"Recovery blocked: {exc}")
            return False

    def confirm_recovery(self):
        plan = self.preview
        if plan is None or not self.execute_button.isEnabled():
            return False
        if self.merge.currentData() != plan.merge_audit_id:
            self._invalidate()
            return False
        answer = QMessageBox.question(
            self, ("Confirm live merge recovery" if application_scope(self.host) else ("Confirm temporary distinct-edition recovery" if self.distinct else "Confirm temporary merge recovery")),
            f"Reverse merge audit: {plan.merge_audit_id}\n"
            f"Restore game ID: {plan.retired_game_id}\n"
            f"Preserve game ID: {plan.survivor_game_id}\n"
            f"Restore original ownership and preferences for {len(plan.original_versions)} existing versions.\n\n"
            "Both audits and unrelated edits remain. A new validated safety backup is required. "
            + ("This changes the live application library. No game files change."
               if application_scope(self.host) else "Only this disposable database will change."),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self.status.setText("Recovery cancelled. No changes made.")
            return False
        if self.preview is not plan or self.merge.currentData() != plan.merge_audit_id:
            self._invalidate()
            return False
        try:
            execute = (self.host._execute_reviewed_distinct_recovery if self.distinct
                       else self.host._execute_reviewed_recovery)
            result = execute(self.database_path, plan)
        except Exception as exc:
            self._invalidate()
            self.status.setText(f"Recovery declined. Review again: {exc}")
            QMessageBox.warning(self, "Sandbox recovery declined", str(exc))
            return False
        self.accept()
        self.host._refresh_after_recovery(result)
        return True

    def done(self, result):
        self._invalidate()
        super().done(result)


class SandboxDistinctEditionRecoveryDialog(SandboxMergeRecoveryDialog):
    distinct = True
