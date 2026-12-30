"""Human-controlled, sandbox-capable spreadsheet import execution window.

Extends the already tested read-only ImportReviewPanel without changing its code.
Decisions are delegated to ImportExecutionDraft; the transaction backend is the
only writer. This panel never imports on preview or selection changes.
"""
from __future__ import annotations

from pathlib import Path
from contextlib import closing
import sqlite3

from PySide6.QtCore import QModelIndex, Qt
from PySide6.QtWidgets import (
    QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPlainTextEdit, QPushButton, QVBoxLayout, QWidget,
)

from .grid_adapter import LibraryGridAdapter
from .import_execution import ImportExecutionDraft
from .import_mapping import PreparedImport, prepare_import
from .import_review_model import ImportReviewSession
from .import_review_view import ImportReviewPanel, ImportReviewTableModel
from .title_aliases import alias_snapshot
from .staged_identity_review import (
    saved_identity_snapshot_current, staged_identity_evidence,
)


LABELS = {
    "create_game": "Create New Game",
    "add_version": "Add Console Version",
    "use_version": "Match Existing Version",
    "skip": "Skip",
}


class ExecutionReviewModel(ImportReviewTableModel):
    """Read the effective decision from the independent execution bridge."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.draft: ImportExecutionDraft | None = None

    def data(self, index: QModelIndex, role=Qt.ItemDataRole.DisplayRole):
        if (index.isValid() and index.column() == 5 and self.session is not None
                and self.draft is not None):
            item = self.draft.decision_for(self.session.plan.rows[index.row()].source_row)
            if role == Qt.ItemDataRole.DisplayRole:
                package_ui = getattr(self.parent(), "auto_review_ui", None)
                mapped = getattr(package_ui, "package_approval", None)
                if item is not None and item.action == "skip" and mapped is not None:
                    number = self.session.plan.rows[index.row()].source_row
                    if number in mapped.collection_rows:
                        return "Mapped as Collection"
                if item is not None and getattr(self.parent(), "_historical_reused", {}).get(item.source_row) == item:
                    return "Previously imported (skip)"
                return LABELS.get(item.action, "Not reviewed") if item else "Not reviewed"
            if role == Qt.ItemDataRole.ToolTipRole and item:
                return f"Explicitly selected: {LABELS[item.action]}"
        return super().data(index, role)


class ExecutableImportReviewPanel(ImportReviewPanel):
    """GUI for review -> choose game/version -> confirm -> transactional import.

    The destination is always chosen by the caller; no default library is
    created and no scanning or file changes happen merely from opening the UI.
    """

    def __init__(self, database_path: str | Path, backup_directory: str | Path,
                 parent=None, *, on_imported=None, hosted_footer=False,
                 auto_review_on_load=False, validate_target=None):
        super().__init__(parent)
        self.auto_review_on_load = bool(auto_review_on_load)
        self.database_path = Path(database_path)
        self.backup_directory = Path(backup_directory)
        self.on_imported = on_imported
        self.validate_target = validate_target
        self.draft: ImportExecutionDraft | None = None
        self._finalized = False
        self._staged_evidence_stale = False
        self.setObjectName("executableImportReview")
        self.safety.setText(
            "IMPORT REVIEW — No records change until you click Import and confirm. "
            "Unresolved rows cannot be imported."
        )
        self.model = ExecutionReviewModel(self)
        self.filter.setSourceModel(self.model)
        self.table.selectionModel().currentRowChanged.connect(lambda *_: self._refresh_selection())
        self.table.selectionModel().selectionChanged.connect(lambda *_: self._refresh_selection())

        matching = QWidget(self)
        matching.setObjectName("importMatchControls")
        group = QVBoxLayout(matching)
        group.setContentsMargins(4, 5, 4, 5)
        group.setSpacing(5)
        group.addWidget(QLabel("Match an existing game (explicit selection required):"))

        choices = QHBoxLayout()
        self.game_combo = QComboBox(matching)
        self.game_combo.setObjectName("importTargetGame")
        self.game_combo.setMinimumWidth(230)
        self.game_combo.addItem("Select existing game...", "")
        self.version_combo = QComboBox(matching)
        self.version_combo.setObjectName("importTargetVersion")
        self.version_combo.setMinimumWidth(230)
        self.version_combo.addItem("Select exact console version...", "")
        choices.addWidget(self.game_combo, 1)
        choices.addWidget(self.version_combo, 1)
        group.addLayout(choices)

        buttons = QHBoxLayout()
        self.attach_button = QPushButton("Add Console Version", matching)
        self.attach_button.setObjectName("importAttachVersion")
        self.match_button = QPushButton("Match Existing Version", matching)
        self.match_button.setObjectName("importMatchVersion")
        self.separate_button = QPushButton("Keep as Separate Game", matching)
        self.separate_button.setObjectName("importKeepSeparate")
        self.reuse_button = QPushButton("Reuse Previous Import", matching)
        self.reuse_button.setObjectName("importReusePrevious")
        for button in (self.attach_button, self.match_button, self.separate_button, self.reuse_button):
            buttons.addWidget(button)
        group.addLayout(buttons)
        # The matching options are important for duplicates, but should not
        # permanently crowd a 1,000-row review table.
        self.match_controls = matching
        self.match_toggle = QPushButton("Show existing-game matching options ▸", self)
        self.match_toggle.setObjectName("toggleImportMatching")
        self.match_toggle.setCheckable(True)
        self.match_toggle.setToolTip("Expand to attach or match an existing game or console version.")
        self.match_controls.setHidden(True)
        self.layout().insertWidget(self.layout().count() - 1, self.match_toggle)
        self.layout().insertWidget(self.layout().count() - 1, matching)
        self.match_toggle.toggled.connect(self._toggle_matching_controls)
        self.recheck_evidence_button = QPushButton("Recheck Saved-Game Evidence", self)
        self.recheck_evidence_button.setObjectName("recheckStagedIdentityEvidence")
        self.recheck_evidence_button.setToolTip(
            "Compare saved library title/version/alias records with the prepared "
            "import snapshot. This cannot approve a match or edit the library.")
        self.layout().insertWidget(
            self.layout().indexOf(self.review_splitter), self.recheck_evidence_button)
        self.recheck_evidence_button.clicked.connect(self._refresh_selection)

        self.execution_status = QLabel("Choose a spreadsheet; all import decisions are initially unapproved.", self)
        self.execution_status.setObjectName("executionStatus")
        self.execution_status.setWordWrap(True)
        self.execute_button = QPushButton("Import Approved Games...", self)
        self.execute_button.setObjectName("executeApprovedImport")
        self.execute_button.setEnabled(False)
        # Standalone reviews keep their original footer. The containing dialog
        # hosts these same two widgets beside Close, avoiding a redundant row.
        if not hosted_footer:
            execute_bar = QHBoxLayout()
            execute_bar.addWidget(self.execution_status, 1)
            execute_bar.addWidget(self.execute_button)
            self.layout().addLayout(execute_bar)

        self.attach_button.clicked.connect(self.attach_selected)
        self.match_button.clicked.connect(self.match_selected)
        self.separate_button.clicked.connect(self.separate_selected)
        self.reuse_button.clicked.connect(self.reuse_selected)
        self.execute_button.clicked.connect(self.execute_import)
        self._refresh_selection()
        from .import_auto_review_gui import ImportAutoReviewUI
        self.auto_review_ui = ImportAutoReviewUI(self)
        # Keep editing in the same import workspace, hidden until a new game
        # is selected. No extra windows, screens or automatic title writes.
        self._title_editor_row = None
        self._title_review_actions = {}
        self.title_bar = QWidget(self)
        self.title_bar.setObjectName("importTitleEditor")
        title_layout = QHBoxLayout(self.title_bar)
        title_layout.setContentsMargins(4, 3, 4, 3)
        title_layout.setSpacing(7)
        title_layout.addWidget(QLabel("Library title:", self.title_bar))
        self.title_entry = QLineEdit(self.title_bar)
        self.title_entry.setObjectName("importDisplayTitle")
        self.title_entry.setToolTip("New display title only; original spreadsheet name stays unchanged")
        title_layout.addWidget(self.title_entry, 1)
        self.confirm_title_button = QPushButton("Confirm Rename", self.title_bar)
        self.confirm_title_button.setObjectName("confirmImportTitle")
        self.keep_title_button = QPushButton("Keep Original", self.title_bar)
        self.keep_title_button.setObjectName("keepOriginalImportTitle")
        self.later_title_button = QPushButton("Review Later", self.title_bar)
        self.later_title_button.setObjectName("deferImportTitle")
        for button in (self.confirm_title_button, self.keep_title_button,
                       self.later_title_button):
            title_layout.addWidget(button)
        self.title_bar.setHidden(True)
        self.layout().insertWidget(self.layout().indexOf(self.review_splitter), self.title_bar)
        self.confirm_title_button.clicked.connect(self.confirm_import_title)
        self.keep_title_button.clicked.connect(self.keep_original_import_title)
        self.later_title_button.clicked.connect(self.defer_import_title)
        # Multi-row title approvals have a separate, single-click batch action.
        # All ordinary matching/rename commands remain single-row only.
        self.batch_title_bar = QWidget(self)
        self.batch_title_bar.setObjectName("importBatchTitleBar")
        batch_layout = QHBoxLayout(self.batch_title_bar)
        batch_layout.setContentsMargins(4, 3, 4, 3)
        batch_layout.setSpacing(7)
        self.batch_title_label = QLabel("", self.batch_title_bar)
        self.batch_title_label.setObjectName("importBatchTitleCount")
        self.batch_title_button = QPushButton(
            "Accept Suggested Titles for Selected...", self.batch_title_bar)
        self.batch_title_button.setObjectName("acceptSelectedImportTitles")
        self.batch_title_button.setToolTip(
            "Preview and stage eligible suggested display titles. "
            "Original spreadsheet values remain unchanged.")
        batch_layout.addWidget(self.batch_title_label, 1)
        batch_layout.addWidget(self.batch_title_button)
        self.batch_title_bar.setHidden(True)
        self.layout().insertWidget(
            self.layout().indexOf(self.review_splitter), self.batch_title_bar)
        self.batch_title_button.clicked.connect(self.accept_selected_suggested_titles)
        self._sync_title_editor()
        self._sync_batch_title_controls()
        if self.auto_review_on_load:
            # The normal application scans automatically. Hide these duplicate
            # actions without removing the tested underlying functions.
            self.auto_review_ui.scan_button.hide()
            self.auto_review_ui.bulk_button.hide()

    def _sync_title_editor(self, *, force=False):
        if not hasattr(self, "title_bar"):
            return
        number = self._selected_row_number()
        row = None if self.session is None or number is None else self.session.get_row(number)
        choice = (None if self.draft is None or number is None
                  else self.draft.decision_for(number))
        editable = bool(row is not None and choice is not None and
                        choice.action == "create_game" and not self._finalized)
        self.title_bar.setHidden(not editable)
        if not editable:
            self._title_editor_row = None
            return
        if force or self._title_editor_row != number:
            self._title_editor_row = number
            suggestion = self.auto_review_ui.title_suggestions.get(number)
            action = self._title_review_actions.get(number)
            default = (choice.display_title or
                       (suggestion.proposed_title if suggestion is not None
                        and action not in {"kept", "later"} else row.title_or_package))
            self.title_entry.setText(default)
        self.keep_title_button.setEnabled(
            choice.display_title is not None or
            number in self.auto_review_ui.title_suggestions)
        self.later_title_button.setEnabled(
            number in self.auto_review_ui.title_suggestions)

    def _selected_source_rows(self) -> tuple[int, ...]:
        """Map visible selected proxy rows back to immutable source row IDs."""
        if self.session is None:
            return ()
        numbers = set()
        for index in self.table.selectionModel().selectedRows(0):
            mapped = self.filter.mapToSource(index)
            if mapped.isValid() and 0 <= mapped.row() < len(self.session.plan.rows):
                numbers.add(self.session.plan.rows[mapped.row()].source_row)
        return tuple(sorted(numbers))

    def _batch_title_candidates(self) -> tuple[dict[int, str], dict[int, str]]:
        """Never override manual decisions or risky identities in a batch."""
        proposed, excluded = {}, {}
        if self.draft is None or self._finalized or not hasattr(self, "auto_review_ui"):
            return proposed, excluded
        for number in self._selected_source_rows():
            suggestion = self.auto_review_ui.title_suggestions.get(number)
            choice = self.draft.decision_for(number)
            action = self._title_review_actions.get(number)
            if suggestion is None:
                excluded[number] = "No automatic title suggestion"
            elif choice is None or choice.action != "create_game":
                excluded[number] = "Not an approved new game"
            elif choice.allow_duplicate:
                excluded[number] = "Explicit duplicate/identity decision requires individual review"
            elif choice.display_title is not None or action in {"renamed", "kept", "later"}:
                excluded[number] = "Already reviewed or manually edited"
            elif not self._title_group_allows(number, suggestion.proposed_title):
                excluded[number] = "Shared game/collection identity requires individual review"
            else:
                proposed[number] = suggestion.proposed_title
        return proposed, excluded

    def _sync_batch_title_controls(self):
        if not hasattr(self, "batch_title_bar"):
            return
        selected = self._selected_source_rows()
        multiple = len(selected) > 1 and not self._finalized
        self.batch_title_bar.setHidden(not multiple)
        if not multiple:
            return
        proposed, excluded = self._batch_title_candidates()
        self.batch_title_label.setText(
            f"{len(selected)} rows selected · {len(proposed)} suggested titles eligible"
            + (f" · {len(excluded)} excluded" if excluded else ""))
        self.batch_title_button.setEnabled(bool(proposed))

    def _confirm_bulk_title_preview(self, proposed: dict[int, str],
                                    excluded: dict[int, str]) -> bool:
        """One scrollable before/after preview and one explicit confirmation."""
        dialog = QDialog(self)
        dialog.setWindowTitle("Confirm Selected Title Suggestions")
        dialog.setObjectName("confirmBulkImportTitles")
        dialog.resize(820, 480)
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(
            f"Stage {len(proposed)} suggested display titles? "
            f"{len(excluded)} selected rows will be left unchanged.\n"
            "No database or spreadsheet changes happen now. "
            "A separate final Import confirmation is still required.", dialog))
        preview = QPlainTextEdit(dialog)
        preview.setObjectName("bulkImportTitlePreview")
        preview.setReadOnly(True)
        lines = ["ELIGIBLE TITLE CHANGES", ""]
        for number, title in proposed.items():
            row = self.session.get_row(number)
            lines.extend((f"Row {number} [{row.platform}]",
                          f"  Original: {row.title_or_package}",
                          f"  Suggested: {title}", ""))
        if excluded:
            lines.extend(("SELECTED ROWS LEFT UNCHANGED", ""))
            for number, reason in excluded.items():
                lines.append(f"Row {number}: {reason}")
        preview.setPlainText("\n".join(lines))
        layout.addWidget(preview, 1)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok |
            QDialogButtonBox.StandardButton.Cancel, parent=dialog)
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(
            f"Stage {len(proposed)} Titles")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        return dialog.exec() == QDialog.DialogCode.Accepted

    def accept_selected_suggested_titles(self) -> bool:
        if len(self._selected_source_rows()) < 2 or self._finalized or self.draft is None:
            return False
        proposed, excluded = self._batch_title_candidates()
        if not proposed or not self._confirm_bulk_title_preview(proposed, excluded):
            return False
        # Re-evaluate after the user has viewed the modal dialog: source, choices,
        # or selection might have changed. A stale preview cannot authorize edits.
        current, _ = self._batch_title_candidates()
        if current != proposed:
            QMessageBox.warning(self, "Selection Changed",
                                "The selected titles changed. Review the batch again.")
            return False
        try:
            # ImportExecutionDraft validates each title and rolls back all
            # pending changes if any single title collides or is invalid.
            self.draft.set_display_titles(proposed)
        except (ValueError, RuntimeError, PermissionError, TypeError) as exc:
            QMessageBox.warning(self, "Bulk Titles Not Accepted", str(exc))
            return False
        actions = {number: "renamed" for number in proposed}
        self._title_review_actions.update(actions)
        self.model.set_approved_display_titles(self.draft.display_title_changes())
        self.auto_review_ui.mark_title_actions(actions)
        self._refresh_summary()
        self._refresh_selection()
        return True

    def _title_group_allows(self, number: int, proposed: str) -> bool:
        """Do not rename one member of a shared logical game independently."""
        from .title_identity import title_key
        row = self.session.get_row(number)
        for group in self.auto_review_ui.cross_console_groups:
            if number in group.source_rows:
                return title_key(proposed, row.platform) == title_key(group.title, row.platform)
        package = self.auto_review_ui.package_approval
        if package is not None:
            for proposal in package.report.proposals:
                if proposal.evidence != "explicit_column_c":
                    continue
                for member in proposal.members:
                    if (row.platform.casefold() == member.platform.casefold() and
                            title_key(row.title_or_package, row.platform) ==
                            title_key(member.game_title, member.platform)):
                        return proposed == row.title_or_package
        return True

    def _update_title_ui(self, number: int, action: str):
        self._title_review_actions[number] = action
        self.model.set_approved_display_titles(self.draft.display_title_changes())
        self.model.announce_changed(number)
        self.auto_review_ui.mark_title_action(number, action)
        self._refresh_summary()
        self._refresh_selection()
        self._sync_title_editor(force=True)

    def confirm_import_title(self):
        number = self._selected_row_number()
        if number is None or self.draft is None:
            return False
        row = self.session.get_row(number)
        proposed = self.title_entry.text().strip()
        current = self.draft.decision_for(number)
        if current is None or current.action != "create_game" or self._finalized:
            return False
        if not self._title_group_allows(number, proposed):
            QMessageBox.warning(self, "Group / Collection Title",
                "This title is linked to a multi-console identity or explicit collection member. "
                "Multi-console records must use their shared logical title, "
                "and explicit collection members must keep their original title "
                "during import. Use the Title Editor afterward for other changes.")
            return False
        response = QMessageBox.question(
            self, "Confirm Game Title",
            f"Original spreadsheet title: {row.title_or_package}\n"
            f"Approved library title: {proposed}\n\n"
            "This only changes the pending display title. The source spreadsheet "
            "and its recorded original title will remain unchanged. "
            "The database is not modified until you separately confirm Import.\n\n"
            "Use this display title?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if response != QMessageBox.StandardButton.Yes:
            return False
        try:
            self.draft.set_display_title(number, proposed)
        except (ValueError, RuntimeError, PermissionError) as exc:
            QMessageBox.warning(self, "Title Not Accepted", str(exc))
            return False
        self._update_title_ui(
            number, "renamed" if proposed != row.title_or_package else "kept")
        return True

    def keep_original_import_title(self):
        number = self._selected_row_number()
        if number is None or self.draft is None or self._finalized:
            return False
        try:
            self.draft.set_display_title(number, None)
        except (ValueError, RuntimeError, PermissionError) as exc:
            QMessageBox.warning(self, "Title Not Accepted", str(exc))
            return False
        self._update_title_ui(number, "kept")
        return True

    def defer_import_title(self):
        number = self._selected_row_number()
        if number is None or self.draft is None or self._finalized:
            return False
        try:
            self.draft.set_display_title(number, None)
        except (ValueError, RuntimeError, PermissionError) as exc:
            QMessageBox.warning(self, "Title Not Accepted", str(exc))
            return False
        # Review Later is intentionally a draft-only choice in this milestone;
        # no deferred decision is silently written into the library.
        self._update_title_ui(number, "later")
        return True

    def _toggle_matching_controls(self, expanded: bool) -> None:
        self.match_controls.setHidden(not expanded)
        self.match_toggle.setText(
            "Hide existing-game matching options ▾" if expanded
            else "Show existing-game matching options ▸"
        )

    def load_file(self, path, *, platform_fallback=None):
        """Prepare against the *current* library snapshot, with no writes."""
        snapshot = []
        for game in LibraryGridAdapter(self.database_path).load():
            for version in game["versions"]:
                snapshot.append({"game_id": game["id"], "title": game["title"],
                                 "platform": version["platform"]})
        with closing(sqlite3.connect(self.database_path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            aliases = alias_snapshot(db)
        plan = prepare_import(path, platform_fallback=platform_fallback,
                              existing_versions=snapshot, existing_aliases=aliases)
        self.set_plan(plan)

    def _create_draft(self, plan):
        return ImportExecutionDraft(plan, database_path=self.database_path,
                                    backup_directory=self.backup_directory)

    def set_plan(self, plan: PreparedImport):
        """Install new, independent decisions; discard approvals for old source."""
        if not isinstance(plan, PreparedImport):
            raise TypeError("Expected prepared import plan")
        draft = self._create_draft(plan)
        self._staged_evidence_stale = False
        if hasattr(self, 'auto_review_ui'):
            self.auto_review_ui.reset_for_new_plan()
        if hasattr(self, '_title_review_actions'):
            self._title_review_actions.clear()
            self._title_editor_row = None
        self.draft = None
        self.model.draft = None
        super().set_plan(plan)
        self.draft = draft
        self.model.draft = draft
        self._finalized = False
        self._historical_reused = {}
        if self.auto_review_on_load:
            try:
                numbers = draft.reuse_previous_imports()
                self._historical_reused = {number: draft.decision_for(number) for number in numbers}
            except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
                QMessageBox.warning(self, "Previous Import Review Required",
                                    "Historical import evidence could not be validated: " + str(exc))
        self._load_targets()
        self._refresh_summary()
        self._refresh_selection()
        if hasattr(self, 'auto_review_ui'):
            if self.auto_review_on_load:
                self.auto_review_ui.run_on_load()
            else:
                self.auto_review_ui.refresh_actions()

    def _load_targets(self):
        self.game_combo.clear()
        self.game_combo.addItem("Select existing game...", "")
        self.version_combo.clear()
        self.version_combo.addItem("Select exact console version...", "")
        if self.draft is None:
            return
        for game in self.draft.existing_games:
            consoles = ", ".join(v["platform"] for v in game["versions"]) or "No console"
            self.game_combo.addItem(
                f"{game['title']} — {consoles} [{game['id'][:8]}]", game["id"]
            )
            for version in game["versions"]:
                edition = f" ({version['edition']})" if version["edition"] else ""
                self.version_combo.addItem(
                    f"{game['title']} — {version['platform']}{edition} [{version['id'][:8]}]",
                    version["id"],
                )

    def _update_row(self, number):
        self.model.announce_changed(number)
        self._refresh_selection()
        self._refresh_summary()
        if hasattr(self, 'auto_review_ui'):
            self.auto_review_ui.after_decision()

    def _mapped_collection_count(self):
        """Collection container skips are bookkeeping, not skipped games."""
        ui = getattr(self, 'auto_review_ui', None)
        approval = getattr(ui, 'package_approval', None)
        if approval is None or self.draft is None:
            return 0
        return sum(
            self.draft.decision_for(n) is not None and
            self.draft.decision_for(n).action == 'skip'
            for n in approval.collection_rows
        )

    def _refresh_summary(self):
        if self.draft is None:
            if hasattr(self, "execute_button"):
                self.execute_button.setEnabled(False)
            return super()._refresh_summary()
        counts = self.draft.summary()
        mapped = self._mapped_collection_count()
        self.summary_label.setText(
            f"{counts.create} approved new-game rows · {counts.attach_version} add version · "
            f"{counts.match_version} matched · {counts.skipped - mapped} skipped games · "
            f"{mapped} collection containers mapped · {counts.unresolved} unresolved"
        )
        if self._staged_evidence_stale:
            self.execution_status.setText(
                "Import review outdated: saved-game records changed or are unavailable. "
                "Reload the spreadsheet review before importing. Existing draft "
                "decisions cannot authorize an import from this snapshot."
            )
        else:
            self.execution_status.setText(
                "Ready for final confirmation." if counts.ready else
                f"Resolve all {counts.unresolved} remaining rows, or explicitly skip them."
            )
        if self.auto_review_on_load and self._finalized:
            self.execution_status.setText("Import completed. Import again to review the no-change result.")
        else:
            reused = sum(self.draft.decision_for(number) == decision
                         for number, decision in getattr(self, "_historical_reused", {}).items())
            if reused:
                self.summary_label.setText(self.summary_label.text() +
                    f" | {reused} previously imported (will be skipped)")
        self.execute_button.setEnabled(
            (self.auto_review_on_load and self._finalized) or
            (counts.ready and not self._finalized and counts.total > 0
             and not self._staged_evidence_stale)
        )

    def _staged_snapshot_is_current(self) -> bool:
        """Never reuse candidate evidence after relevant stored-library changes."""
        if self.draft is None or self._staged_evidence_stale:
            return False
        try:
            current = saved_identity_snapshot_current(
                self.database_path,
                existing_games=self.draft.existing_games,
                existing_aliases=self.draft.existing_aliases,
            )
        except (OSError, ValueError, RuntimeError, sqlite3.Error, TypeError):
            current = False
        if not current:
            self._staged_evidence_stale = True
        return not self._staged_evidence_stale

    def _refresh_selection(self):
        super()._refresh_selection()
        if not hasattr(self, "attach_button"):
            return
        number = self._selected_row_number()
        row = None if self.session is None or number is None else self.session.get_row(number)
        active = row is not None and self.draft is not None and not self._finalized
        for widget in (self.skip_button, self.attach_button, self.match_button,
                       self.separate_button, self.reuse_button, self.approve_button):
            widget.setEnabled(active)
        self.reset_button.setEnabled(active and self.draft.decision_for(number) is not None)
        if active:
            self.approve_button.setEnabled(ImportReviewSession.can_create(row))
            decision = self.draft.decision_for(number)
            if decision:
                self.details.append(f"\nChosen decision: {LABELS.get(decision.action, decision.action)}")
        if hasattr(self, 'auto_review_ui') and number is not None:
            self.auto_review_ui.add_selection_explanation()
        pending = self.draft.decision_for(number) if active else None
        if pending is not None and pending.display_title is not None:
            self.details.append(
                f"\nApproved pending library title: {pending.display_title}\n"
                f"Original source title retained: {row.title_or_package}")
        if hasattr(self, "recheck_evidence_button"):
            self.recheck_evidence_button.setEnabled(
                row is not None and self.draft is not None and not self._finalized)
        if row is not None and self.draft is not None:
            # Recheck the original draft's title/version/alias snapshot using
            # one query-only transaction before displaying saved candidates.
            # A detected change latches until the source is loaded anew; the
            # imported decisions and immutable source evidence are not edited.
            if not self._staged_snapshot_is_current():
                # Keep immutable source provenance visible even while saved
                # game/version candidates are withheld as stale.
                self.details.append(
                    "\nSTAGED SOURCE ROW — ORIGINAL SPREADSHEET EVIDENCE\n"
                    f"Worksheet: {self.session.plan.worksheet} | Source row: {row.source_row}\n"
                    f"Source SHA-256: {self.session.plan.source_sha256}\n"
                    f"Original title: {row.title_or_package}\n"
                    f"Original console: {row.platform}\n"
                    "STORED LIBRARY CHANGED OR UNAVAILABLE — Candidate evidence "
                    "from this import draft is hidden. Reload the spreadsheet "
                    "review to obtain a fresh library snapshot. Existing draft "
                    "decisions are not refreshed or approved automatically.")
            else:
                evidence = staged_identity_evidence(
                    self.session.plan, row,
                    existing_games=self.draft.existing_games,
                    existing_aliases=self.draft.existing_aliases,
                )
                self.details.append("\n" + evidence.as_text())
                try:
                    historical = self.draft.prior_import_evidence(number)
                    if historical is not None:
                        self.details.append("\n" + historical.as_text())
                except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
                    self.details.append("\nPrevious import evidence unavailable; "
                                        "review required: " + str(exc))
                    self.reuse_button.setEnabled(False)
        self._sync_title_editor()
        self._sync_batch_title_controls()
        # A selection/recheck can discover that an otherwise ready import
        # draft is obsolete. Update the footer immediately, not just the
        # candidate details; the independent execute_import guard stays.
        if self._staged_evidence_stale and hasattr(self, "execution_status"):
            self._refresh_summary()

    def _apply(self, number, operation, *, preview_choice=None):
        if number is None or self.draft is None or self._finalized:
            return False
        try:
            operation()
        except (ValueError, RuntimeError, PermissionError, OSError, sqlite3.Error) as exc:
            QMessageBox.warning(self, "Decision Blocked", str(exc))
            return False
        if self.session:
            self.session.reset(number)
            if preview_choice == "create":
                self.session.approve_new(number)
            elif preview_choice == "skip":
                self.session.skip(number)
        self._update_row(number)
        return True

    def approve_selected(self):
        number = self._selected_row_number()
        return self._apply(number, lambda: self.draft.create_new(number), preview_choice="create")

    def skip_selected(self):
        number = self._selected_row_number()
        return self._apply(number, lambda: self.draft.skip(number), preview_choice="skip")

    def reset_selected(self):
        number = self._selected_row_number()
        return self._apply(number, lambda: self.draft.reset(number))

    def _ask_mismatch(self, title, target):
        if title.strip().casefold() == target.strip().casefold():
            return True
        return (QMessageBox.question(
            self, "Confirm Different Titles",
            f"Source game: {title}\nSelected game: {target}\n\n"
            "These titles differ. Are you certain they are the same logical game?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes)

    def attach_selected(self):
        number = self._selected_row_number()
        gid = self.game_combo.currentData()
        if number is None or not gid or self.draft is None:
            return False
        row = self.session.get_row(number)
        game = next((g for g in self.draft.existing_games if g["id"] == gid), None)
        if not game or not self._ask_mismatch(row.title_or_package, game["title"]):
            return False
        same_platform = any(v["platform"].strip().casefold() == row.platform.strip().casefold()
                            for v in game["versions"])
        confirm_duplicate = False
        if same_platform:
            confirm_duplicate = (QMessageBox.question(
                self, "Duplicate Console Version",
                "The selected game already has this console. Add another version anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) == QMessageBox.StandardButton.Yes)
            if not confirm_duplicate:
                return False
        return self._apply(number, lambda: self.draft.attach_version(
            number, gid, confirm_title_mismatch=True,
            allow_duplicate_platform=confirm_duplicate))

    def match_selected(self):
        number = self._selected_row_number()
        vid = self.version_combo.currentData()
        if number is None or not vid or self.draft is None:
            return False
        row = self.session.get_row(number)
        game = next((g for g in self.draft.existing_games
                     if any(v["id"] == vid for v in g["versions"])), None)
        if game is None or not self._ask_mismatch(row.title_or_package, game["title"]):
            return False
        return self._apply(number, lambda: self.draft.match_version(
            number, vid, confirm_title_mismatch=True))

    def separate_selected(self):
        number = self._selected_row_number()
        if number is None or self.draft is None:
            return False
        if QMessageBox.question(
            self, "Create Separate Game?",
            "This may create a game with the same name and console as an existing record. "
            "Keep it as a separate logical game?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return False
        return self._apply(number, lambda: self.draft.create_separate(
            number, confirm_separate=True))

    def reuse_selected(self):
        number = self._selected_row_number()
        return self._apply(number, lambda: self.draft.reuse_previous_import(number))

    def show_summary(self):
        if self.draft is None:
            return
        summary = self.draft.summary()
        mapped = self._mapped_collection_count()
        QMessageBox.information(
            self, "Import Decision Summary" if self._finalized else
                  "Import Decision Summary — No Import Performed",
            f"Source rows: {summary.total}\nApproved new-game rows: {summary.create}\n"
            f"New console versions: {summary.attach_version}\n"
            f"Existing versions matched: {summary.match_version}\n"
            f"Collection containers mapped: {mapped}\n"
            f"Actually skipped game rows: {summary.skipped - mapped}\n"
            f"Unresolved rows: {summary.unresolved}\n\n" +
            ("This import has been completed." if self._finalized else
             "Nothing has been imported. A separate confirmation is required.")
        )

    def _confirmation_copy(self):
        return ("Confirm Permanent Import",
                "Review the operations and every approved title override below. "
                "Only confirming this dialog can begin the backup-protected import.",
                "Import Approved Games")

    def _confirm_permanent_import(self, summary: str,
                                  renamed: dict[int, str]) -> bool:
        """One final, scrollable review before any permanent database write.

        Import titles are display-only proposals; the source plan and original
        spreadsheet cells are deliberately not modified by this dialog.
        """
        dialog = QDialog(self)
        dialog.setObjectName("confirmPermanentImport")
        title, instruction, accept_label = self._confirmation_copy()
        dialog.setWindowTitle(title)
        dialog.resize(880, 530)
        dialog.setMinimumSize(620, 380)
        layout = QVBoxLayout(dialog)

        warning = QLabel(instruction, dialog)
        warning.setWordWrap(True)
        layout.addWidget(warning)

        preview = QPlainTextEdit(dialog)
        preview.setObjectName("permanentImportPreview")
        preview.setReadOnly(True)
        lines = [summary.rstrip(), "", "APPROVED DISPLAY-TITLE OVERRIDES", ""]
        if renamed:
            for number, title in sorted(renamed.items()):
                row = self.session.get_row(number)
                lines.extend((
                    f"Source row {number} [{row.platform}]",
                    f"  Original: {row.title_or_package}",
                    f"  Import title: {title}",
                    "",
                ))
        else:
            lines.append("None — no source-title overrides are approved.")
        lines.extend((
            "",
            "A validated pre-import backup is required before changes. "
            "Source hashes, title identities and console collisions "
            "are rechecked at import time.",
        ))
        preview.setPlainText("\n".join(lines))
        layout.addWidget(preview, 1)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok |
            QDialogButtonBox.StandardButton.Cancel, parent=dialog)
        buttons.setObjectName("permanentImportButtons")
        buttons.button(QDialogButtonBox.StandardButton.Ok).setText(
            accept_label)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setDefault(True)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        return dialog.exec() == QDialog.DialogCode.Accepted

    def execute_import(self):
        if self.draft is None:
            return False
        if self._finalized:
            if self.auto_review_on_load:
                QMessageBox.information(self, "Spreadsheet Already Imported",
                    "This review has already completed. No duplicate entries were added. "
                    "Reload the spreadsheet to review any subsequent library changes.")
            return False
        # Detect a changed library before presenting confirmation. The
        # transactional importer's independent locked checks remain mandatory.
        self._refresh_selection()
        if not self._staged_snapshot_is_current():
            QMessageBox.warning(
                self, "Import Review Outdated",
                "Saved-game identity records changed or could not be read. "
                "Reload the spreadsheet review before choosing import actions.")
            return False
        counts = self.draft.summary()
        mapped = self._mapped_collection_count()
        if not counts.ready:
            QMessageBox.warning(self, "Import Not Ready", "Every source row needs a decision or an explicit Skip.")
            return False
        renamed = self.draft.display_title_changes()
        package_approval = (self.auto_review_ui.package_approval
                            if hasattr(self, "auto_review_ui") else None)
        package_text = (f"\nAuto-mapped collections: {len(package_approval.report.proposals)} "
                        f"({sum(len(p.members) for p in package_approval.report.proposals)} game links)\n"
                        if package_approval is not None else "")
        cross_groups = (self.auto_review_ui.cross_console_groups
                        if hasattr(self, "auto_review_ui") else ())
        cross_text = (f"\nIdentified cross-console game groups: {len(cross_groups)} "
                      f"({sum(len(g.source_rows) for g in cross_groups)} source rows).\n"
                      "These confirmed source rows will share logical games, "
                      "retaining their individual console versions.\n"
                      if cross_groups else "")
        summary = (
            f"Destination: {self.database_path}\n\n"
            f"Approved new-game rows: {counts.create}\n"
            f"Add console versions: {counts.attach_version}\n"
            f"Match existing versions: {counts.match_version}\n"
            f"Collection containers mapped: {mapped}\n"
            f"Actually skipped game rows: {counts.skipped - mapped}\n"
            f"Approved display-title changes: {len(renamed)}\n"
            + package_text + cross_text
        )
        if not self._confirm_permanent_import(summary, renamed):
            return False
        package_result = None
        try:
            if self.validate_target is not None:
                self.validate_target()
            if package_approval is not None:
                from .package_import_coordinator import execute_package_aware_import
                package_result = execute_package_aware_import(
                    self.draft.plan, self.draft.decisions(),
                    database_path=self.database_path,
                    backup_directory=self.backup_directory,
                    confirmed=True, approve_packages=True)
                result = package_result.games
            elif cross_groups:
                # A generic CSV can also contain several console versions of
                # one logical game, without containing any collection packages.
                # Consolidate their approved versions inside the same verified
                # backup/transaction as the ordinary spreadsheet importer.
                from dataclasses import replace
                from .transactional_import import execute_approved_import
                from .cross_console_identity import consolidate_in_transaction
                merged = [0]
                def group_versions(db):
                    merged[0] = consolidate_in_transaction(
                        db, self.draft.plan, self.draft.decisions(), cross_groups)
                result = execute_approved_import(
                    self.draft.plan, self.draft.decisions(),
                    database_path=self.database_path,
                    backup_directory=self.backup_directory,
                    in_transaction_extension=group_versions,
                    extension_will_write=lambda db: False)
                if merged[0]:
                    result = replace(result,
                        created_games=result.created_games - merged[0],
                        added_versions=result.added_versions + merged[0])
            else:
                result = self.draft.execute(confirmed=True)
        except (ValueError, RuntimeError, PermissionError, OSError, sqlite3.Error) as exc:
            QMessageBox.critical(self, "Import Not Completed", f"Import stopped safely:\n{exc}")
            self._refresh_summary()
            return False
        self._finalized = True
        if hasattr(self, 'auto_review_ui'):
            self.auto_review_ui.freeze()
        self.safety.setText("IMPORT COMPLETED — Changes were applied to the selected library. "
                            "Review the results below or select a new spreadsheet.")
        self._refresh_selection()
        self._refresh_summary()
        QMessageBox.information(
            self, "Import Completed",
            f"New games: {result.created_games}\nNew console versions: {result.added_versions}\n"
            f"Existing versions matched: {result.matched_versions}\n"
            f"Imported verification recorded: {result.marked_imported_verified}\n"
            f"Skipped game rows: {max(0, result.skipped - mapped)}\n"
            f"Collection containers mapped: {mapped}\n"
            f"Previously imported: {result.already_imported}\n" +
            (f"Collections created: {package_result.created_packages}\n"
             f"Game-to-package links: {package_result.linked_members}\n"
             f"Games added from collections: {package_result.package_created_games}\n"
             if package_result is not None else "") +
            f"Backup: {result.backup_path or '(No changes made)'}"
        )
        if self.on_imported:
            self.on_imported()
        return True
