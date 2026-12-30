"""Graphical single-use sandbox based on the ordinary import decision editor."""
import sqlite3

from PySide6.QtWidgets import QDialog, QLabel, QMessageBox, QPushButton, QVBoxLayout

from .generated_import_execution import GeneratedImportExecution
from .import_workflow_view import ExecutableImportReviewPanel


class ScopedImportExecutionPanel(ExecutableImportReviewPanel):
    def __init__(self, scope, parent=None, *, persist_reviewed=False, validate_current=None):
        if type(scope) is not GeneratedImportExecution:
            raise ValueError("Exact generated execution sandbox required.")
        self.scope = scope
        self.persist_reviewed = persist_reviewed is True
        self.saved_result = None
        self.validate_current = validate_current
        super().__init__(scope.target, scope.backup_directory, parent, auto_review_on_load=False)
        self.browse_button.hide()
        self.safety.setText("DISPOSABLE IMPORT SANDBOX — the original library is never updated.")
        self.execute_button.setText("Import into Disposable Copy...")
        if self.persist_reviewed:
            self.safety.setText("Reviewed import is saved as a new generated library. Original database and spreadsheet stay unchanged.")
            self.execute_button.setText("Import & Save Library...")
        self.set_plan(scope.plan)
        self.source_label.setText(f"{scope.original_source.name} — {scope.plan.worksheet}")
        self.source_label.setToolTip(str(scope.original_source))

    def _create_draft(self, plan):
        return self.scope.create_draft(plan)

    def load_file(self, path, *, platform_fallback=None):
        raise PermissionError("Close this sandbox and select another file in the preview.")

    def set_plan(self, plan):
        if plan is not self.scope.plan or self.draft is not None:
            raise ValueError("Exact single sandbox source plan required.")
        super().set_plan(plan)

    def _staged_snapshot_is_current(self):
        if self.draft is None or self._finalized:
            return False
        try:
            self.scope._check_pristine()
        except (OSError, ValueError):
            self._staged_evidence_stale = True
            return False
        return super()._staged_snapshot_is_current()

    def _confirmation_copy(self):
        if self.persist_reviewed:
            return ("Confirm Reviewed Import",
                    "Approve these exact changes to a new generated library. The original and spreadsheet are unchanged; a validated backup and completed receipt are required.",
                    "Import & Save Library")
        return ("Confirm Disposable Import",
                "Review every operation and title override. Only the isolated generated copy "
                "can change; a validated backup is required before writing. Closing the sandbox "
                "discards the copy and backup when safe.",
                "Import into Disposable Copy")

    def execute_import(self):
        if self.draft is None or self._finalized or self.scope._attempted:
            return False
        try:
            if callable(self.validate_current):
                self.validate_current(self.scope.review.placement)
            if not self._staged_snapshot_is_current():
                raise ValueError("Original source or generated target changed.")
            counts = self.draft.summary()
            choices = self.draft.decisions()
            renamed = self.draft.display_title_changes()
            package_preview, groups = self.scope.review_options(self.draft)
            summary = [
                ("SAVE NEW GENERATED LIBRARY — original remains unchanged." if self.persist_reviewed else
                 "DISPOSABLE COPY ONLY — close to discard after review."),
                f"Original source: {self.scope.original_source}",
                f"Generated destination: {self.scope.target}",
                f"Create: {counts.create} | Add console: {counts.attach_version} | "
                f"Match: {counts.match_version} | Skip: {counts.skipped}",
            ]
            if package_preview:
                summary.append("Source-backed collections (separate approval through this confirmation):")
                for proposal in package_preview.report.proposals:
                    summary.append(f"  {proposal.name} [{proposal.platform}] — {len(proposal.members)} "
                                   f"members; source rows {proposal.source_rows}")
            if groups:
                summary.append("Approved create rows in these exact console groups may be consolidated:")
                for group in groups:
                    summary.append(f"  {group.title} — rows {group.source_rows}; {', '.join(group.platforms)}")
            if not self._confirm_permanent_import("\n".join(summary), renamed):
                return False
            if self.draft.decisions() != choices or self.scope.review_options(self.draft) != (package_preview, groups):
                raise ValueError("Review changed during confirmation; import refused.")
            if callable(self.validate_current):
                self.validate_current(self.scope.review.placement)
            result, packages = self.scope.execute(
                self.draft, confirmed=True, approve_packages=package_preview is not None,
                cross_console=bool(groups), resource_gate=self.scope.review.placement.resource_gate)
        except (OSError, ValueError, PermissionError, RuntimeError, sqlite3.Error) as exc:
            if self.scope._attempted:
                self._finalized = True
                self.auto_review_ui.freeze()
            self._refresh_summary()
            anchor = self.scope.recovery_receipt
            notice = (f"\nIndependent restart receipt: {anchor.anchor_path}" if anchor is not None else "")
            QMessageBox.warning(self, "Sandbox Import Not Completed",
                                f"{exc}\nClose the sandbox before retrying. "
                                "Any interrupted execution evidence is retained." + notice)
            return False
        if self.persist_reviewed:
            from .generated_reviewed_library import save_imported_library
            try:
                self.saved_result = save_imported_library(self.scope, confirmed=True)
            except (OSError, ValueError, PermissionError, RuntimeError, sqlite3.Error) as exc:
                self.scope._retain()
                self._finalized = True
                self.auto_review_ui.freeze()
                self._refresh_summary()
                QMessageBox.warning(self, "Import Saved Copy Unavailable",
                                    f"The import completed in its isolated copy, but publication failed. Exact evidence retained: {exc}")
                return False
        self._finalized = True
        self.auto_review_ui.freeze()
        self.safety.setText("SANDBOX IMPORT COMPLETED — only the disposable copy changed.")
        self._refresh_selection()
        self._refresh_summary()
        if self.saved_result is not None:
            self.safety.setText("Reviewed import saved. The new library will open immediately.")
            QMessageBox.information(self, "Library Imported",
                                    f"Created: {result.created_games} | Added versions: {result.added_versions} | Matched: {result.matched_versions}\n"
                                    f"Saved generated library receipt: {self.saved_result[1]}")
            if isinstance(self.parent(), QDialog):
                self.parent().accept()
            return True
        QMessageBox.information(
            self, "Disposable Import Completed",
            f"Created: {result.created_games}\nAdded versions: {result.added_versions}\n"
            f"Matched: {result.matched_versions}\nSkipped: {result.skipped}\n"
            f"Collections: {packages.created_packages if packages else 0}\n"
            f"Validated backup: {result.backup_path or 'Not needed (no changes)'}\n"
            f"Restart receipt: {self.scope.recovery_receipt.anchor_path}\n"
            "Closing this sandbox discards the verified copy and backup.")
        return True


class ScopedImportExecutionDialog(QDialog):
    def __init__(self, review, plan, parent=None, *, persist_reviewed=False, validate_current=None):
        super().__init__(parent)
        self.scope = GeneratedImportExecution(review, plan, confirmed=True, development_mode=True)
        try:
            self.setWindowTitle("Game Archive Manager — Disposable Import Sandbox")
            self.resize(1220, 830)
            layout = QVBoxLayout(self)
            notice = QLabel("Review import decisions. The original library and spreadsheet remain unchanged."
                            if persist_reviewed else
                            f"WORKING COPY ONLY: {self.scope.target}\n"
                            "No production changes. Backups and the copy are isolated under the selected runtime.")
            notice.setWordWrap(True)
            layout.addWidget(notice)
            self.review = ScopedImportExecutionPanel(self.scope, self, persist_reviewed=persist_reviewed,
                validate_current=validate_current)
            layout.addWidget(self.review, 1)
            close = QPushButton("Back to Preview" if persist_reviewed else "Close Disposable Sandbox")
            close.clicked.connect(self.reject)
            if persist_reviewed:
                from .workspace_tabs import compact_button
                from PySide6.QtWidgets import QHBoxLayout
                for button in self.review.findChildren(QPushButton):
                    compact_button(button)
                row = QHBoxLayout()
                row.addStretch(1)
                row.addWidget(compact_button(close))
                layout.addLayout(row)
            else:
                layout.addWidget(close)
        except BaseException:
            self.scope.cleanup()
            raise

    def done(self, result):
        self.scope.cleanup()
        super().done(result)
