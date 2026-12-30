"""Human-controlled, sandbox-capable spreadsheet import execution window.

Extends the already tested read-only ImportReviewPanel without changing its code.
Decisions are delegated to ImportExecutionDraft; the transaction backend is the
only writer. This panel never imports on preview or selection changes.
"""
from __future__ import annotations

from pathlib import Path
import sqlite3

from PySide6.QtCore import QModelIndex, Qt
from PySide6.QtWidgets import (
    QComboBox, QHBoxLayout, QLabel, QMessageBox, QPushButton, QVBoxLayout,
    QWidget,
)

from .grid_adapter import LibraryGridAdapter
from .import_execution import ImportExecutionDraft
from .import_mapping import PreparedImport, prepare_import
from .import_review_model import ImportReviewSession
from .import_review_view import ImportReviewPanel, ImportReviewTableModel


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
                 parent=None, *, on_imported=None):
        super().__init__(parent)
        self.database_path = Path(database_path)
        self.backup_directory = Path(backup_directory)
        self.on_imported = on_imported
        self.draft: ImportExecutionDraft | None = None
        self._finalized = False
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

        execute_bar = QHBoxLayout()
        self.execution_status = QLabel("Choose a spreadsheet; all import decisions are initially unapproved.")
        self.execution_status.setObjectName("executionStatus")
        self.execution_status.setWordWrap(True)
        execute_bar.addWidget(self.execution_status, 1)
        self.execute_button = QPushButton("Import Approved Games...", self)
        self.execute_button.setObjectName("executeApprovedImport")
        self.execute_button.setEnabled(False)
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
        plan = prepare_import(path, platform_fallback=platform_fallback,
                              existing_versions=snapshot)
        self.set_plan(plan)

    def set_plan(self, plan: PreparedImport):
        """Install new, independent decisions; discard approvals for old source."""
        if not isinstance(plan, PreparedImport):
            raise TypeError("Expected prepared import plan")
        draft = ImportExecutionDraft(plan, database_path=self.database_path,
                                     backup_directory=self.backup_directory)
        if hasattr(self, 'auto_review_ui'):
            self.auto_review_ui.reset_for_new_plan()
        self.draft = None
        self.model.draft = None
        super().set_plan(plan)
        self.draft = draft
        self.model.draft = draft
        self._finalized = False
        self._load_targets()
        self._refresh_summary()
        self._refresh_selection()
        if hasattr(self, 'auto_review_ui'):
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
        self.execution_status.setText(
            "Ready for final confirmation." if counts.ready else
            f"Resolve all {counts.unresolved} remaining rows, or explicitly skip them."
        )
        self.execute_button.setEnabled(counts.ready and not self._finalized and counts.total > 0)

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
        if hasattr(self, 'auto_review_ui'):
            self.auto_review_ui.add_selection_explanation()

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

    def execute_import(self):
        if self.draft is None or self._finalized:
            return False
        counts = self.draft.summary()
        mapped = self._mapped_collection_count()
        if not counts.ready:
            QMessageBox.warning(self, "Import Not Ready", "Every source row needs a decision or an explicit Skip.")
            return False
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
        response = QMessageBox.question(
            self, "Confirm Permanent Import",
            f"Destination: {self.database_path}\n\n"
            f"Approved new-game rows: {counts.create}\nAdd console versions: {counts.attach_version}\n"
            f"Match existing versions: {counts.match_version}\n"
            f"Collection containers mapped: {mapped}\n"
            f"Actually skipped game rows: {counts.skipped - mapped}\n"
            + package_text + cross_text + "\n"
            "A verified pre-import backup will be created before any changes. "
            "Import these approved records into this library?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if response != QMessageBox.StandardButton.Yes:
            return False
        package_result = None
        try:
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
