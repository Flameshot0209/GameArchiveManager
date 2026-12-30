"""Explicit logical-game merge review in a disposable editor only."""
from __future__ import annotations

from contextlib import closing
import sqlite3

from PySide6.QtCore import Qt, QSignalBlocker
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel, QMessageBox,
    QPlainTextEdit, QPushButton, QVBoxLayout,
)

from .logical_game_merge_preview import preview_logical_game_merge, preview_distinct_edition_merge


from .sandbox_record_dialog import application_scope

class SandboxLogicalGameMergeDialog(QDialog):
    distinct = False

    def __init__(self, host, database_path, selected_game=None):
        super().__init__(host)
        self.host = host
        self.database_path = database_path
        self.preview = None
        self.setWindowTitle("Temporary Sandbox — Preserve Distinct Editions" if self.distinct
                            else "Temporary Sandbox — Merge Logical Games")
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.resize(850, 650)
        layout = QVBoxLayout(self)
        notice = QLabel(
            "TEMPORARY COPY ONLY — consolidate two genuinely identical logical games. "
            "The source game row is retired; all existing version IDs remain. Matching names "
            "do not establish equivalence. Closing the sandbox discards edits and backups."
        )
        if self.distinct:
            notice.setText("TEMPORARY COPY ONLY — preserve every distinct named edition and stable version ID. "
                           "Confirm genuinely equivalent logical games; unspecified or matching edition labels "
                           "require separate review. No game files change. Closing discards edits and backups.")
        if application_scope(host):
            self.setWindowTitle(self.windowTitle().replace("Temporary Sandbox", "Application Library"))
            notice.setText("LIVE APPLICATION LIBRARY - reviewed changes are saved permanently. "
                           "Validated backups remain. No game files are moved or deleted.")
        notice.setWordWrap(True)
        layout.addWidget(notice)
        form = QFormLayout()
        self.source, self.survivor, self.preferred = QComboBox(), QComboBox(), QComboBox()
        for widget, name, label in (
            (self.source, "mergeRetiredGame", "Game to retire:"),
            (self.survivor, "mergeSurvivingGame", "Surviving game:"),
            (self.preferred, "mergePreferredVersion", "Preferred version after merge:"),
        ):
            widget.setObjectName(name)
            widget.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            widget.setMinimumContentsLength(30)
            form.addRow(label, widget)
        layout.addLayout(form)
        self.details = QPlainTextEdit()
        self.details.setObjectName("mergePreflightDetails")
        self.details.setReadOnly(True)
        layout.addWidget(self.details, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        buttons = QHBoxLayout()
        self.preview_button = QPushButton("Review Merge")
        self.preview_button.setObjectName("previewLogicalGameMerge")
        self.execute_button = QPushButton("Confirm Sandbox Merge...")
        self.execute_button.setObjectName("confirmSandboxLogicalGameMerge")
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        for widget in (self.preview_button, self.execute_button, close):
            buttons.addWidget(widget)
        layout.addLayout(buttons)

        self.games = {}
        with closing(sqlite3.connect(database_path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            for gid, title in db.execute("SELECT id,title FROM games ORDER BY title COLLATE NOCASE,id"):
                self.games[gid] = (title, [])
            for vid, gid, platform, edition, preferred in db.execute(
                "SELECT id,game_id,platform,edition,is_preferred FROM game_versions "
                "ORDER BY platform COLLATE NOCASE,id"
            ):
                if gid not in self.games:
                    raise ValueError("A version has no logical game.")
                self.games[gid][1].append((vid, platform, edition, preferred))

        self.source.addItem("Choose the game to retire", None)
        for gid in self.games:
            self.source.addItem(self._game_label(gid), gid)
        self.source.setCurrentIndex(max(0, self.source.findData(selected_game)))
        self._source_changed()
        self.source.currentIndexChanged.connect(self._source_changed)
        self.survivor.currentIndexChanged.connect(self._pair_changed)
        self.preferred.currentIndexChanged.connect(self._invalidate)
        self.preview_button.clicked.connect(self.review_merge)
        self.execute_button.clicked.connect(self.confirm_merge)

    def _game_label(self, gid):
        title, versions = self.games[gid]
        consoles = ", ".join(dict.fromkeys(row[1] for row in versions)) or "no versions"
        return f"{title} — {consoles} [{gid}]"

    def _source_changed(self, *_):
        with QSignalBlocker(self.survivor):
            self.survivor.clear()
            self.survivor.addItem("Choose a different surviving game", None)
            for gid in self.games:
                if gid != self.source.currentData():
                    self.survivor.addItem(self._game_label(gid), gid)
        self._pair_changed()

    def _pair_changed(self, *_):
        with QSignalBlocker(self.preferred):
            self.preferred.clear()
            self.preferred.addItem("Choose one existing version", None)
            if self.source.currentData() and self.survivor.currentData():
                for gid in (self.source.currentData(), self.survivor.currentData()):
                    title, versions = self.games[gid]
                    for vid, platform, edition, preferred in versions:
                        self.preferred.addItem(
                            f"{platform}{' / ' + edition if edition else ''}"
                            f"{' (originally preferred)' if preferred else ''} — {title} [{vid}]", vid
                        )
        self._invalidate()

    def _selection(self):
        return self.source.currentData(), self.survivor.currentData(), self.preferred.currentData()

    def _invalidate(self, *_):
        self.preview = None
        self.execute_button.setEnabled(False)
        source, survivor, _ = self._selection()
        self.preview_button.setEnabled(bool(source and survivor and source != survivor))
        self.details.setPlainText("Choose both games and a preferred version, then Review Merge.")
        self.status.setText("No merge reviewed. No changes made.")

    def review_merge(self):
        self._invalidate()
        source, survivor, preferred = self._selection()
        if not source or not survivor or source == survivor:
            return False
        try:
            self.host._check_transfer_target(self.database_path, scoped_operation="merge")
            review = preview_distinct_edition_merge if self.distinct else preview_logical_game_merge
            plan = review(
                self.database_path, source, survivor, preferred_version_id=preferred,
            )
            self.host._check_transfer_target(self.database_path, scoped_operation="merge")
            self.preview = plan
            self.details.setPlainText(plan.as_text())
            self.execute_button.setEnabled(plan.eligible_for_further_review)
            self.status.setText(
                "Review complete. Confirm only if these are the same logical game."
                if plan.eligible_for_further_review else
                "Merge blocked. Resolve the listed conflicts or choose different records."
            )
            return True
        except Exception as exc:
            self.status.setText(f"Review unavailable: {exc}")
            return False

    def confirm_merge(self):
        plan = self.preview
        if plan is None or not plan.eligible_for_further_review or not self.execute_button.isEnabled():
            return False
        expected = (plan.source.game_id, plan.survivor.game_id, plan.preferred_version_id)
        if self._selection() != expected:
            self._invalidate()
            return False
        answer = QMessageBox.question(
            self, ("Confirm live merge" if application_scope(self.host) else ("Confirm temporary distinct-edition merge" if self.distinct else "Confirm temporary logical-game merge")),
            f"Confirm these are genuinely the same logical game.\n"
            f"Retire: {plan.source.title} [{plan.source.game_id}]\n"
            f"Keep: {plan.survivor.title} [{plan.survivor.game_id}]\n"
            f"Preferred version ID: {plan.preferred_version_id}\n"
            f"All {len(plan.proposed_versions)} stable version IDs and their attachments remain.\n\n"
            + ("The retired game row is removed from the LIVE library. Its previous ID, title and ownership "
               "remain in the audit and validated backup. No game files change."
               if application_scope(self.host) else
               "The retired game row is removed only in the disposable copy; its previous ID, title "
               "and ownership remain in the audit and validated backup. No automatic restoration, "
               "original library write or game file change will occur."),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self.status.setText("Merge cancelled. No changes made.")
            return False
        if self.preview is not plan or self._selection() != expected:
            self._invalidate()
            return False
        try:
            execute = (self.host._execute_reviewed_distinct_merge if self.distinct
                       else self.host._execute_reviewed_merge)
            result = execute(self.database_path, plan)
        except Exception as exc:
            self._invalidate()
            self.status.setText(f"Merge declined. Review again: {exc}")
            QMessageBox.warning(self, "Sandbox merge declined", str(exc))
            return False
        self._invalidate()
        self.accept()
        self.host._refresh_after_merge(result)
        return True

    def done(self, result):
        self._invalidate()
        super().done(result)


class SandboxDistinctEditionMergeDialog(SandboxLogicalGameMergeDialog):
    distinct = True
