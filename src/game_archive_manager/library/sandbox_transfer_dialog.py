"""Explicit selection and review for a transfer in the disposable editor."""
from __future__ import annotations

from contextlib import closing
import sqlite3

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel, QMessageBox,
    QPlainTextEdit, QPushButton, QVBoxLayout,
)

from .version_transfer_preview import preview_version_transfer


from .sandbox_record_dialog import application_scope

class SandboxVersionTransferDialog(QDialog):
    """Only the disposable host may execute the reviewed operation."""

    def __init__(self, host, database_path, selected_game=None, selected_version=None):
        super().__init__(host)
        self.host = host
        self.database_path = database_path
        self.preview = None
        self.setWindowTitle("Temporary Sandbox — Transfer Console Version")
        self.setWindowModality(Qt.WindowModality.WindowModal)
        self.resize(850, 690)
        layout = QVBoxLayout(self)
        notice = QLabel(
            "TEMPORARY COPY ONLY — move an existing version record, not game files. "
            "Both logical games and the version ID remain. Closing the sandbox discards edits."
        )
        if application_scope(host):
            self.setWindowTitle(self.windowTitle().replace("Temporary Sandbox", "Application Library"))
            notice.setText("LIVE APPLICATION LIBRARY - reviewed changes are saved permanently. "
                           "Validated backups remain. No game files are moved or deleted.")
        notice.setWordWrap(True)
        layout.addWidget(notice)

        form = QFormLayout()
        self.source = QComboBox()
        self.version = QComboBox()
        self.destination = QComboBox()
        self.replacement = QComboBox()
        for widget, name, label in (
            (self.source, "transferSourceGame", "Source game:"),
            (self.version, "transferExistingVersion", "Existing console version:"),
            (self.destination, "transferDestinationGame", "Destination game:"),
            (self.replacement, "transferReplacementPreferred", "Replacement preferred:"),
        ):
            widget.setObjectName(name)
            widget.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
            widget.setMinimumContentsLength(30)
            form.addRow(label, widget)
        layout.addLayout(form)
        self.reassign_aliases = QCheckBox('Review reassignment of all source aliases exclusively scoped to the moving version')
        self.reassign_aliases.setObjectName('reassignMovingConsoleAliases')
        layout.addWidget(self.reassign_aliases)
        self.reassign_aliases.toggled.connect(self._invalidate)
        self.narrow_aliases = QCheckBox('Review narrowing destination global aliases to its one original console')
        self.narrow_aliases.setObjectName('narrowDestinationGlobalAliases')
        layout.addWidget(self.narrow_aliases)
        self.narrow_aliases.toggled.connect(self._invalidate)
        self.narrow_source = QCheckBox('Review narrowing source global aliases to its one remaining console (remove departing coverage)')
        self.narrow_source.setObjectName('narrowSourceGlobalAliases')
        layout.addWidget(self.narrow_source)
        self.narrow_source.toggled.connect(self._invalidate)
        self.details = QPlainTextEdit()
        self.details.setObjectName("transferPreflightDetails")
        self.details.setReadOnly(True)
        layout.addWidget(self.details, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        buttons = QHBoxLayout()
        self.preview_button = QPushButton("Review Transfer")
        self.preview_button.setObjectName("previewVersionTransfer")
        self.execute_button = QPushButton("Confirm Sandbox Transfer...")
        self.execute_button.setObjectName("confirmSandboxVersionTransfer")
        self.execute_button.setEnabled(False)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        for widget in (self.preview_button, self.execute_button, close):
            buttons.addWidget(widget)
        layout.addLayout(buttons)

        # Read the chooser metadata in a single consistent snapshot. Neither
        # the chooser nor this dialog grants permission to write.
        self.games = {}
        with closing(sqlite3.connect(
            database_path.as_uri() + "?mode=ro", uri=True, timeout=10
        )) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            for gid, title in db.execute(
                "SELECT id,title FROM games ORDER BY title COLLATE NOCASE,id"
            ):
                self.games[gid] = (title, [])
            for vid, gid, platform, edition, preferred in db.execute(
                "SELECT id,game_id,platform,edition,is_preferred FROM game_versions "
                "ORDER BY platform COLLATE NOCASE,id"
            ):
                if gid not in self.games:
                    raise ValueError("A version has no logical game.")
                self.games[gid][1].append((vid, platform, edition, preferred))

        self.source.addItem("Choose a source game", None)
        for gid in self.games:
            self.source.addItem(self._game_label(gid), gid)
        self.source.setCurrentIndex(max(0, self.source.findData(selected_game)))
        self._source_changed()
        if selected_version is not None:
            index = self.version.findData(selected_version)
            if index >= 0:
                self.version.setCurrentIndex(index)
                self._version_changed()

        self.source.currentIndexChanged.connect(self._source_changed)
        self.version.currentIndexChanged.connect(self._version_changed)
        self.destination.currentIndexChanged.connect(self._reset_alias_choice)
        self.replacement.currentIndexChanged.connect(self._invalidate)
        self.preview_button.clicked.connect(self.review_transfer)
        self.execute_button.clicked.connect(self.confirm_transfer)

    def _game_label(self, gid):
        title, versions = self.games[gid]
        consoles = ", ".join(dict.fromkeys(row[1] for row in versions)) or "no versions"
        return f"{title} — {consoles} [{gid}]"

    @staticmethod
    def _version_label(row):
        vid, platform, edition, preferred = row
        return f"{platform}{' / ' + edition if edition else ''}{' (preferred)' if preferred else ''} [{vid}]"

    def _source_changed(self, *_):
        with QSignalBlocker(self.reassign_aliases), QSignalBlocker(self.narrow_aliases), QSignalBlocker(self.narrow_source):
            self.reassign_aliases.setChecked(False)
            self.narrow_aliases.setChecked(False)
            self.narrow_source.setChecked(False)
        gid = self.source.currentData()
        with QSignalBlocker(self.version), QSignalBlocker(self.destination):
            self.version.clear()
            self.version.addItem("Choose an existing version", None)
            for row in self.games.get(gid, ("", []))[1]:
                self.version.addItem(self._version_label(row), row[0])
            self.destination.clear()
            self.destination.addItem("Choose a different destination game", None)
            for other in self.games:
                if other != gid:
                    self.destination.addItem(self._game_label(other), other)
        self._version_changed()

    def _version_changed(self, *_):
        with QSignalBlocker(self.reassign_aliases), QSignalBlocker(self.narrow_aliases), QSignalBlocker(self.narrow_source):
            self.reassign_aliases.setChecked(False)
            self.narrow_aliases.setChecked(False)
            self.narrow_source.setChecked(False)
        versions = self.games.get(self.source.currentData(), ("", []))[1]
        vid = self.version.currentData()
        moving = next((row for row in versions if row[0] == vid), None)
        with QSignalBlocker(self.replacement):
            self.replacement.clear()
            if moving is not None and moving[3]:
                self.replacement.addItem("Choose a remaining source version", None)
                for row in versions:
                    if row[0] != vid:
                        self.replacement.addItem(self._version_label(row), row[0])
                self.replacement.setEnabled(True)
            else:
                self.replacement.addItem("Not required", None)
                self.replacement.setEnabled(False)
        self._invalidate()

    def _reset_alias_choice(self, *_):
        with QSignalBlocker(self.reassign_aliases), QSignalBlocker(self.narrow_aliases), QSignalBlocker(self.narrow_source):
            self.reassign_aliases.setChecked(False)
            self.narrow_aliases.setChecked(False)
            self.narrow_source.setChecked(False)
        self._invalidate()

    def _selection(self):
        return (self.source.currentData(), self.destination.currentData(),
                self.version.currentData(), self.replacement.currentData())

    def _invalidate(self, *_):
        self.preview = None
        self.execute_button.setEnabled(False)
        source, destination, version, _ = self._selection()
        self.preview_button.setEnabled(bool(source and destination and version))
        self.details.setPlainText("Select both games and an existing version, then choose Review Transfer.")
        self.status.setText("No transfer reviewed. No changes made.")

    def review_transfer(self):
        self._invalidate()
        source, destination, version, replacement = self._selection()
        if not (source and destination and version):
            return False
        try:
            self.host._check_transfer_target(self.database_path, scoped_operation="transfer")
            plan = preview_version_transfer(
                self.database_path, source, destination, version,
                replacement_preferred_version_id=replacement,
                reassign_moving_aliases=self.reassign_aliases.isChecked(),
                narrow_destination_aliases=self.narrow_aliases.isChecked(),
                narrow_source_aliases=self.narrow_source.isChecked(),
            )
            self.host._check_transfer_target(self.database_path, scoped_operation="transfer")
            self.preview = plan
            self.details.setPlainText(plan.as_text())
            self.execute_button.setEnabled(plan.eligible_for_further_review)
            self.status.setText(
                "Review complete. Confirm only if this is the intended transfer."
                if plan.eligible_for_further_review else
                "Transfer blocked. Resolve the listed conflicts or choose different records."
            )
            return True
        except Exception as exc:
            self.status.setText(f"Review unavailable: {exc}")
            return False

    def confirm_transfer(self):
        plan = self.preview
        if plan is None or not plan.eligible_for_further_review or not self.execute_button.isEnabled():
            return False
        expected = (plan.source.game_id, plan.destination.game_id,
                    plan.version.version_id, plan.replacement_preferred_version_id)
        if (self._selection() != expected or self.reassign_aliases.isChecked() != plan.reassign_moving_aliases
                or self.narrow_aliases.isChecked() != plan.narrow_destination_aliases
                or self.narrow_source.isChecked() != plan.narrow_source_aliases):
            self._invalidate()
            return False
        answer = QMessageBox.question(
            self, "Confirm live version transfer" if application_scope(self.host) else "Confirm temporary version transfer",
            f"Move {plan.version.platform} / {plan.version.edition or 'base edition'}\n"
            f"From: {plan.source.title} [{plan.source.game_id}]\n"
            f"To: {plan.destination.title} [{plan.destination.game_id}]\n"
            f"Existing version ID: {plan.version.version_id}\n\n"
            f"Source preferred after: {plan.source_preferred_after}\n"
            f"Destination preferred after: {plan.destination_preferred_after}\n\n"
            + (f"{len(plan.preserved_deferrals)} saved Review Later decision(s) will remain "
               "unchanged; changed evidence may require fresh recommendation review.\n\n"
               if plan.preserved_deferrals else "")
            + ("Explicit alias ownership changes:\n" + "\n".join(
                f"{m.title} / {m.scope} [{m.alias_id}]: {m.source_game_id} → {m.destination_game_id}"
                for m in plan.alias_moves) + "\n\n" if plan.alias_moves else "")
            + ("Explicit alias scope changes:\n" + "\n".join(
                f"{n.title} [{n.alias_id}]: all consoles → {n.scope} (retains {n.retained_version_id}; {'removes departing coverage' if n.owner == plan.source.game_id else 'prevents incoming coverage'})"
                for n in plan.narrowed_aliases) + "\n\n" if plan.narrowed_aliases else "")
            + ("This changes the live application library. A validated backup is retained. No game files change."
               if application_scope(self.host) else
               "Only this disposable database will change. A validated backup is required. "
               "No original library or game files will be changed."),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self.status.setText("Transfer cancelled. No changes made.")
            return False
        # Modal confirmation may have allowed a state/selection change.
        if (self.preview is not plan or self._selection() != expected
                or self.reassign_aliases.isChecked() != plan.reassign_moving_aliases
                or self.narrow_aliases.isChecked() != plan.narrow_destination_aliases
                or self.narrow_source.isChecked() != plan.narrow_source_aliases):
            self._invalidate()
            return False
        try:
            result = self.host._execute_reviewed_transfer(self.database_path, plan)
        except Exception as exc:
            self._invalidate()
            self.status.setText(f"Transfer declined. Review again: {exc}")
            QMessageBox.warning(self, "Sandbox transfer declined", str(exc))
            return False
        self._invalidate()
        self.accept()
        self.host._refresh_after_transfer(result)
        return True

    def done(self, result):
        self._invalidate()
        super().done(result)
