"""Explicit deletion and restoration review for the disposable editor only."""
from __future__ import annotations

from contextlib import closing
import sqlite3

from PySide6.QtCore import Qt, QSignalBlocker
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel, QMessageBox,
    QPlainTextEdit, QPushButton, QVBoxLayout,
)

from .record_deletion import preview_record_deletion


def application_scope(host):
    return bool(getattr(host, "application_owned", False))


def live_confirmation(host, text):
    """Keep reviewed operation details, replace only disposable-scope assurances."""
    if not application_scope(host):
        return text
    for old in ("Only the temporary database changes.", "Only this temporary database changes.",
                "Only this disposable database will change.", "Only this disposable database changes."):
        text = text.replace(old, "")
    return text + "\n\nThis changes the live application library. Game files are not removed. Validated backups are retained."


class _ReviewDialog(QDialog):
    def __init__(self, host, path, title, notice):
        super().__init__(host)
        self.host, self.database_path = host, path
        self.preview = None
        self.setWindowTitle(("Application Library — " if application_scope(host) else "Temporary Sandbox — ") + title)
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.resize(850, 650)
        self.layout_box = QVBoxLayout(self)
        label = QLabel("LIVE APPLICATION LIBRARY - confirmed record changes are permanent; verified backups remain. Game files are not changed. Resolve listed conflicts before confirming." if application_scope(host) else notice)
        label.setWordWrap(True)
        self.layout_box.addWidget(label)
        self.form = QFormLayout()
        self.layout_box.addLayout(self.form)

    def combo(self, name, label):
        widget = QComboBox()
        widget.setObjectName(name)
        widget.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        widget.setMinimumContentsLength(32)
        self.form.addRow(label, widget)
        return widget

    def finish_layout(self, review, confirm, prefix):
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setObjectName(prefix + "Details")
        self.layout_box.addWidget(self.details, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.layout_box.addWidget(self.status)
        buttons = QHBoxLayout()
        self.preview_button = QPushButton(review)
        self.preview_button.setObjectName(prefix + "Review")
        self.execute_button = QPushButton(confirm)
        self.execute_button.setObjectName(prefix + "Confirm")
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        for widget in (self.preview_button, self.execute_button, close):
            buttons.addWidget(widget)
        self.layout_box.addLayout(buttons)
        self.preview_button.clicked.connect(self.review)
        self.execute_button.clicked.connect(self.confirm)

    def _invalidate(self, *_):
        self.preview = None
        self.execute_button.setEnabled(False)
        self.preview_button.setEnabled(self.ready())
        self.details.setPlainText(self.instructions)
        self.status.setText("No operation reviewed. No changes made.")

    def review(self):
        self._invalidate()
        if not self.ready():
            return False
        try:
            plan = self.plan()
            self.preview = plan
            self.details.setPlainText(plan.as_text())
            eligible = getattr(plan, "eligible_for_further_review", True)
            self.execute_button.setEnabled(eligible)
            self.status.setText("Review complete. Confirm only the intended operation."
                                if eligible else "Operation blocked. See listed dependencies or conflicts.")
            return eligible
        except Exception as exc:
            self.status.setText(f"Review blocked: {exc}")
            return False

    def confirm(self):
        plan = self.preview
        if plan is None or not self.execute_button.isEnabled() or not self.matches(plan):
            return False
        answer = QMessageBox.question(
            self, self.confirm_title.replace("temporary ", "") if application_scope(self.host) else self.confirm_title,
            live_confirmation(self.host, self.confirm_text(plan)),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self.status.setText("Cancelled. No changes made.")
            return False
        if self.preview is not plan or not self.matches(plan):
            self._invalidate()
            return False
        try:
            result = self.execute(plan)
        except Exception as exc:
            self._invalidate()
            self.status.setText(f"Operation declined. Review again: {exc}")
            QMessageBox.warning(self, "Sandbox operation declined", str(exc))
            return False
        self.accept()
        self.refresh_host(result)
        return True

    def done(self, result):
        self._invalidate()
        super().done(result)


class SandboxRecordDeletionDialog(_ReviewDialog):
    instructions = "Choose a game, an explicit removal scope, and a replacement preference if required."
    confirm_title = "Confirm temporary database-record removal"

    def __init__(self, host, path, selected_game=None):
        super().__init__(host, path, "Remove Library Records",
                         "TEMPORARY COPY ONLY — remove database records, not game files. "
                         "Existing attachments or identity history block removal. Original IDs "
                         "remain in the validated backup and audit. Closing the sandbox discards "
                         "all edits and backups.")
        self.game = self.combo("deletionGame", "Logical game:")
        self.scope = self.combo("deletionScope", "Removal scope:")
        self.replacement = self.combo("deletionReplacement", "Replacement preferred version:")
        self.games = {}
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            for gid, title in db.execute("SELECT id,title FROM games ORDER BY title COLLATE NOCASE,id"):
                self.games[gid] = (title, [])
            for vid, gid, platform, edition, preferred in db.execute(
                    "SELECT id,game_id,platform,edition,is_preferred FROM game_versions ORDER BY platform,id"):
                self.games[gid][1].append((vid, platform, edition, preferred))
        self.game.addItem("Choose a logical game", None)
        for gid, (title, _) in self.games.items():
            self.game.addItem(f"{title} [{gid}]", gid)
        self.game.setCurrentIndex(max(0, self.game.findData(selected_game)))
        self.finish_layout("Review Removal", "Confirm Removal...", "sandboxDeletion")
        self.game.currentIndexChanged.connect(self._game_changed)
        self.scope.currentIndexChanged.connect(self._scope_changed)
        self.replacement.currentIndexChanged.connect(self._invalidate)
        self._game_changed()

    @staticmethod
    def _version_label(row):
        vid, platform, edition, preferred = row
        return f"{platform}{' / ' + edition if edition else ''}{' (preferred)' if preferred else ''} [{vid}]"

    def _game_changed(self, *_):
        with QSignalBlocker(self.scope):
            self.scope.clear()
            self.scope.addItem("Choose explicit removal scope", None)
            if self.game.currentData() in self.games:
                self.scope.addItem("Whole logical game (all versions)", ("whole", None))
                for row in self.games[self.game.currentData()][1]:
                    self.scope.addItem("Only " + self._version_label(row), ("version", row[0]))
        self._scope_changed()

    def _scope_changed(self, *_):
        with QSignalBlocker(self.replacement):
            self.replacement.clear()
            self.replacement.addItem("No replacement selected", None)
            gid, scope = self.game.currentData(), self.scope.currentData()
            needed = False
            if gid in self.games and scope and scope[0] == "version":
                rows = self.games[gid][1]
                needed = any(row[0] == scope[1] and row[3] for row in rows)
                if needed:
                    for row in rows:
                        if row[0] != scope[1]:
                            self.replacement.addItem(self._version_label(row), row[0])
            self.replacement.setEnabled(needed)
        self._invalidate()

    def ready(self):
        return bool(self.game.currentData() and self.scope.currentData())

    def selection(self):
        scope = self.scope.currentData()
        return (self.game.currentData(), scope[1] if scope else None, self.replacement.currentData())

    def plan(self):
        gid, vid, replacement = self.selection()
        self.host._check_transfer_target(self.database_path, scoped_operation="deletion")
        self.host.change_report()
        plan = preview_record_deletion(self.database_path, gid, version_id=vid,
                                       replacement_preferred_version_id=replacement)
        self.host._check_transfer_target(self.database_path, scoped_operation="deletion")
        return plan

    def matches(self, plan):
        return (self.ready() and plan.eligible_for_further_review
                and self.selection() == (plan.game_id, plan.version_id, plan.replacement_preferred_version_id))

    def confirm_text(self, plan):
        count = len(plan.original_versions) - len(plan.remaining_versions)
        scope = "Whole logical game" if plan.version_id is None else f"Version ID: {plan.version_id}"
        return (f"{plan.original_games[0][1]} [{plan.game_id}]\n{scope}\n"
                f"Remove {count} version record(s).\n"
                f"Replacement preferred ID: {plan.replacement_preferred_version_id or 'not required'}\n\n"
                "Only the temporary database changes. No game files are removed. "
                "A validated backup and audit are required.")

    def execute(self, plan):
        return self.host._execute_reviewed_deletion(self.database_path, plan)

    def refresh_host(self, result):
        self.host._refresh_after_record_operation(result, "Removal")


class SandboxRecordRestorationDialog(_ReviewDialog):
    instructions = "Choose an unrestored deletion from this disposable session."
    confirm_title = "Confirm temporary database-record restoration"

    def __init__(self, host, path):
        super().__init__(host, path, "Restore Deleted Library Records",
                         "TEMPORARY COPY ONLY — restore original IDs, editions and preferences "
                         "from a confirmed deletion in this session. No game files restored. "
                         "Conflicting later edits block restoration; unrelated edits remain.")
        self.deletion = self.combo("restorationDeletionAudit", "Deletion audit:")
        self.deletion.addItem("Choose a deletion from this session", None)
        for aid, label in host._session_deletion_choices(path):
            self.deletion.addItem(label, aid)
        self.finish_layout("Review Restoration", "Confirm Restoration...", "sandboxRestoration")
        self.deletion.currentIndexChanged.connect(self._invalidate)
        self._invalidate()

    def ready(self):
        return bool(self.deletion.currentData())

    def plan(self):
        return self.host._preview_record_restoration(self.database_path, self.deletion.currentData())

    def matches(self, plan):
        return self.deletion.currentData() == plan.deletion_audit_id

    def confirm_text(self, plan):
        return (f"Restore records from deletion audit: {plan.deletion_audit_id}\n"
                f"Game ID: {plan.game_id}\nRestore {len(plan.restored_version_ids)} version record(s) "
                "and original preferences.\n\nBoth audits and unrelated edits remain. "
                "A new validated safety backup is required. Only this temporary database changes.")

    def execute(self, plan):
        return self.host._execute_reviewed_restoration(self.database_path, plan)

    def refresh_host(self, result):
        self.host._refresh_after_record_operation(result, "Restoration")
