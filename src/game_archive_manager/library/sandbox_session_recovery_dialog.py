"""One disposable-session recovery center, with operation-specific validation."""
from __future__ import annotations

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import QPushButton

from .sandbox_record_dialog import _ReviewDialog


class SandboxSessionRecoveryDialog(_ReviewDialog):
    instructions = ("Select an operation to inspect its history. A review-available entry "
                    "still requires validation of its original backup and current state.")
    confirm_title = "Confirm temporary session recovery"

    def __init__(self, host, path):
        super().__init__(host, path, "Session Recovery Center",
                         "TEMPORARY COPY ONLY — review operations from this session. "
                         "Unsupported, reversed and conflicting operations cannot be replayed. "
                         "No original library or game files change. Closing the sandbox discards "
                         "its edits and backups.")
        self.operation = self.combo("sessionRecoveryOperation", "Recorded operation:")
        self.entries = {}
        self.finish_layout("Review Reversal", "Confirm Reversal...", "sessionRecovery")
        self.reload_button = QPushButton("Refresh History")
        self.reload_button.setObjectName("refreshSessionRecoveryHistory")
        self.layout_box.insertWidget(2, self.reload_button)
        self.operation.currentIndexChanged.connect(self._invalidate)
        self.reload_button.clicked.connect(self.reload)
        self.reload()

    def reload(self):
        selected = self.operation.currentData()
        self.entries = {}
        with QSignalBlocker(self.operation):
            self.operation.clear()
            self.operation.addItem("Choose a recorded operation", None)
            try:
                entries = self.host._session_recovery_history(self.database_path)
                self.entries = {entry.audit_id: entry for entry in entries}
                for entry in entries:
                    state = {"review_available": "Review available",
                             "reversed": "Reversed", "later_history": "Blocked",
                             "unsupported": "No reversal", "reversal": "History"}[entry.state]
                    self.operation.addItem(f"{state} — {entry.label} [{entry.audit_id}]", entry.audit_id)
                self.operation.setCurrentIndex(max(0, self.operation.findData(selected)))
            except Exception as exc:
                self._invalidate()
                self.status.setText(f"History unavailable: {exc}")
                return False
        self._invalidate()
        return True

    def ready(self):
        entry = self.entries.get(self.operation.currentData())
        return entry is not None and entry.reviewable

    def _invalidate(self, *_):
        super()._invalidate()
        entry = self.entries.get(self.operation.currentData())
        if entry is not None:
            self.details.setPlainText(entry.as_text())
        elif not self.entries:
            self.details.setPlainText("No recorded operations in this disposable session.")

    def plan(self):
        entry = self.entries[self.operation.currentData()]
        return self.host._preview_session_recovery(self.database_path, entry)

    def matches(self, plan):
        entry = self.entries.get(self.operation.currentData())
        return (entry is not None and entry.reviewable
                and entry == plan.entry)

    def confirm_text(self, plan):
        return (plan.entry.as_text() + "\n\nReverse only this reviewed operation? "
                "The original audit and linked reversal remain in history. "
                "A validated safety backup is required. Only this temporary database changes.")

    def execute(self, plan):
        return self.host._execute_reviewed_session_recovery(self.database_path, plan)

    def refresh_host(self, result):
        if hasattr(result, "deletion_audit_id"):
            self.host._refresh_after_record_operation(result, "Restoration")
        else:
            self.host._refresh_after_recovery(result)
