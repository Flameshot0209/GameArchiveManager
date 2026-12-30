"""Disposable, source-preserving development-only Title Editor snapshot.

The connected SQLite library is opened only in read-only mode. Editor writes,
including its own validated backups/audit trail, target an isolated temporary
snapshot. There is deliberately no write-back, export or production activation.
"""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import json
import re
import sqlite3
from tempfile import TemporaryDirectory
from typing import Callable
import warnings

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QLabel, QMessageBox, QPlainTextEdit, QPushButton, QVBoxLayout,
)

from .editor_view import TitleEditorPanel
from .workspace_tabs import ControlMenu, compact_button
from .grid_adapter import LibraryGridAdapter
from .pre_import_backup import PreImportBackup
from .sandbox_changes import summarize_sandbox_changes, _read_snapshot
from .sandbox_transfer_dialog import SandboxVersionTransferDialog
from .version_transfer import execute_version_transfer
from .logical_game_merge import execute_logical_game_merge, execute_distinct_edition_merge
from .sandbox_merge_dialog import SandboxLogicalGameMergeDialog, SandboxDistinctEditionMergeDialog
from .sandbox_recovery_dialog import SandboxMergeRecoveryDialog, SandboxDistinctEditionRecoveryDialog
from .logical_game_merge_recovery import (
    preview_merge_recovery, execute_merge_recovery,
    preview_distinct_edition_recovery, execute_distinct_edition_recovery,
)
from .record_deletion import execute_record_deletion
from .record_restoration import preview_record_restoration, execute_record_restoration
from .sandbox_record_dialog import SandboxRecordDeletionDialog, SandboxRecordRestorationDialog
from .sandbox_duplicate_dialog import SandboxDuplicateMergeDialog, SandboxDuplicateRecoveryDialog
from .duplicate_version_merge import execute_duplicate_merge
from .duplicate_version_recovery import preview_duplicate_recovery, execute_duplicate_recovery
from .session_recovery import SessionRecoveryEntry, SessionRecoveryReview, session_recovery_history
from .sandbox_session_recovery_dialog import SandboxSessionRecoveryDialog


class DisposableTitleEditorPanel(TitleEditorPanel):
    """A writable editor whose *only* target is a temporary SQLite copy."""

    def __init__(self, source_path, *, on_closed: Callable | None = None, generated_placement=None, on_save_reviewed=None, compact_workspace=False, on_live_commit=None, application_storage=None):
        self._scoped_storage = None
        self.application_owned = application_storage is not None
        self._live_commit = None
        self._live_digest = None
        self.retained_scoped_directory = None
        if application_storage is not None:
            from .application_title_storage import ApplicationTitleStorage
            if (type(application_storage) is not ApplicationTitleStorage
                    or generated_placement is not None or on_save_reviewed is not None
                    or on_live_commit is not None or Path(source_path) != application_storage.database):
                raise ValueError("Exact application-owned live editor context required")
            directory = self._scoped_storage = application_storage
            source = snapshot = directory.database
            baseline = directory.create_session_baseline()
        elif generated_placement is not None:
            from .generated_library_placement import GeneratedLibraryPlacement
            from .generated_title_storage import GeneratedTitleStorage
            if type(generated_placement) is not GeneratedLibraryPlacement:
                raise ValueError("Exact generated library placement required.")
            source = generated_placement.require_library(source_path)
            directory = GeneratedTitleStorage(generated_placement, development_mode=True, confirmed=True)
            self._scoped_storage = directory
            snapshot, baseline = directory.snapshot, directory.baseline
        else:
            source = Path(source_path).expanduser().resolve(strict=True)
            if not source.is_file():
                raise ValueError("The source library must be an existing SQLite file.")

            # Both checks are read-only and refuse foreign, corrupt or stale schemas.
            PreImportBackup._validate(source)
            LibraryGridAdapter(source).load()

            directory = TemporaryDirectory(prefix="GAM_TitleEditor_Sandbox_")
            snapshot = Path(directory.name) / "disposable_library.sqlite3"
            baseline = Path(directory.name) / "initial_library.sqlite3"
            try:
                with closing(sqlite3.connect(
                    source.as_uri() + "?mode=ro", uri=True, timeout=10
                )) as original:
                    original.execute("PRAGMA query_only=ON")
                    with closing(sqlite3.connect(snapshot)) as copied:
                        original.backup(copied)

                PreImportBackup._validate(snapshot)
                LibraryGridAdapter(snapshot).load()
                # The stable session baseline is never opened writable by the UI.
                with closing(sqlite3.connect(
                    snapshot.as_uri() + "?mode=ro", uri=True, timeout=10
                )) as staged:
                    staged.execute("PRAGMA query_only=ON")
                    with closing(sqlite3.connect(baseline)) as unchanged:
                        staged.backup(unchanged)
                PreImportBackup._validate(baseline)
                LibraryGridAdapter(baseline).load()
            except BaseException:
                directory.cleanup()
                raise
        try:
            super().__init__(
                snapshot,
                directory.backups if self.application_owned else Path(directory.name) / "backups",
                development_mode=True,
                **({} if self._scoped_storage is None else {"storage_context": self._scoped_storage}),
            )
        except BaseException:
            directory.cleanup()
            raise

        self._sandbox_directory = directory
        self._sandbox_baseline = baseline
        self._sandbox_source = source
        self._sandbox_closed_callback = on_closed
        self.setObjectName("disposableTitleEditor")
        self.setWindowTitle("Game Archive Manager — TEMPORARY Title Editor Sandbox")
        self.destination.setText(
            "DISPOSABLE SANDBOX — edits affect the temporary copy ONLY.\n"
            "The source library is read-only; nothing is saved back to it.\n"
            f"Source: {source}\n"
            f"Temporary editing copy: {snapshot}\n"
            "Closing this window discards the sandbox and its backups."
        )
        self._transfer_dialog = None
        self._merge_dialog = None
        self._recovery_dialog = None
        self._deletion_dialog = None
        self._restoration_dialog = None
        self._duplicate_dialog = None
        self._duplicate_recovery_dialog = None
        self._distinct_dialog = None
        self._distinct_recovery_dialog = None
        self._session_recovery_dialog = None
        self._transfer_snapshot = snapshot.resolve()
        self._change_review_dialog = None
        self._change_review_text = None
        self.review_changes_button = QPushButton("Review Sandbox Changes...")
        self.review_changes_button.setObjectName("reviewSandboxChanges")
        self.review_changes_button.setToolTip(
            "Compare the temporary editor with its session-start snapshot. "
            "This preview cannot commit changes to the connected library."
        )
        self.review_changes_button.clicked.connect(self.show_change_review)
        self.layout().insertWidget(2, self.review_changes_button)
        self.transfer_button = QPushButton("Transfer Existing Console Version...")
        self.transfer_button.setObjectName("openSandboxVersionTransfer")
        self.transfer_button.setToolTip("Review and explicitly confirm a stable-ID transfer in this temporary copy only.")
        self.transfer_button.clicked.connect(self.open_version_transfer)
        self.layout().insertWidget(3, self.transfer_button)
        self.merge_button = QPushButton("Merge Logical Games...")
        self.merge_button.setObjectName("openSandboxLogicalGameMerge")
        self.merge_button.setToolTip("Review and explicitly confirm consolidation in this temporary copy only.")
        self.merge_button.clicked.connect(self.open_logical_game_merge)
        self.layout().insertWidget(4, self.merge_button)
        self.recovery_button = QPushButton("Undo Logical-Game Merge...")
        self.recovery_button.setObjectName("openSandboxMergeRecovery")
        self.recovery_button.setToolTip("Review recovery of an eligible merge in this temporary session only.")
        self.recovery_button.clicked.connect(self.open_merge_recovery)
        self.layout().insertWidget(5, self.recovery_button)
        self.deletion_button = QPushButton("Remove Library Records...")
        self.deletion_button.setObjectName("openSandboxRecordDeletion")
        self.deletion_button.setToolTip("Review database-record removal only; never delete game files.")
        self.deletion_button.clicked.connect(self.open_record_deletion)
        self.layout().insertWidget(6, self.deletion_button)
        self.restoration_button = QPushButton("Restore Deleted Records...")
        self.restoration_button.setObjectName("openSandboxRecordRestoration")
        self.restoration_button.setToolTip("Review restoration of records deleted in this temporary session.")
        self.restoration_button.clicked.connect(self.open_record_restoration)
        self.layout().insertWidget(7, self.restoration_button)
        self.duplicate_button = QPushButton("Reconcile Duplicate Versions...")
        self.duplicate_button.setObjectName("openSandboxDuplicateMerge")
        self.duplicate_button.setToolTip("Explicitly review overlapping console records; distinct editions remain protected.")
        self.duplicate_button.clicked.connect(self.open_duplicate_merge)
        self.layout().insertWidget(8, self.duplicate_button)
        self.duplicate_recovery_button = QPushButton("Undo Duplicate Consolidation...")
        self.duplicate_recovery_button.setObjectName("openSandboxDuplicateRecovery")
        self.duplicate_recovery_button.clicked.connect(self.open_duplicate_recovery)
        self.layout().insertWidget(9, self.duplicate_recovery_button)
        self.distinct_button = QPushButton("Preserve Distinct Editions...")
        self.distinct_button.setObjectName("openSandboxDistinctMerge")
        self.distinct_button.clicked.connect(self.open_distinct_merge)
        self.layout().insertWidget(10, self.distinct_button)
        self.distinct_recovery_button = QPushButton("Undo Distinct-Edition Merge...")
        self.distinct_recovery_button.setObjectName("openSandboxDistinctRecovery")
        self.distinct_recovery_button.clicked.connect(self.open_distinct_recovery)
        self.layout().insertWidget(11, self.distinct_recovery_button)
        self.session_recovery_button = QPushButton("Session Recovery Center...")
        self.session_recovery_button.setObjectName("openSandboxSessionRecovery")
        self.session_recovery_button.setToolTip("Review session history and supported selective reversals in one place.")
        self.session_recovery_button.clicked.connect(self.open_session_recovery)
        self.layout().insertWidget(12, self.session_recovery_button)
        self.save_reviewed_button = None
        if callable(on_save_reviewed) and self._scoped_storage is not None:
            self.save_reviewed_button = QPushButton("Save as Test Library")
            self.save_reviewed_button.setToolTip("Save a new verified generated library copy and select it in the main library. Never change the original.")
            self.save_reviewed_button.clicked.connect(on_save_reviewed)
            self.layout().insertWidget(0, self.save_reviewed_button)
        self.sandbox_actions_menu = None
        if compact_workspace:
            self.sandbox_actions_menu = ControlMenu("☰  Editor Tools", (
                (self.review_changes_button, self.transfer_button, self.merge_button,
                 self.duplicate_button, self.distinct_button, self.deletion_button),
                (self.recovery_button, self.duplicate_recovery_button, self.distinct_recovery_button,
                 self.restoration_button, self.session_recovery_button),
            ), self)
            self.search_row.insertWidget(0, self.sandbox_actions_menu)
            if self.save_reviewed_button is not None:
                self.layout().removeWidget(self.save_reviewed_button)
                self.search_row.insertWidget(1, compact_button(self.save_reviewed_button))
            for button in self.content_scroll.widget().findChildren(QPushButton):
                compact_button(button)
        self.transfer_notice.setText("Renaming, transfers, merges, edition reconciliation, removal and recovery affect this temporary copy only.")
        if self._scoped_storage is not None and not self.application_owned:
            self.destination.setText(
                "SCOPED GENERATED TITLE SANDBOX — temporary title editing, transfers, merges and recovery.\n"
                f"Original read-only source: {source}\nScoped editing copy: {snapshot}\n"
                "Closing removes exact tracked scratch and backup files if safe; unfamiliar evidence is retained."
            )
            self.transfer_notice.setText("All supported title operations remain scoped to the generated temporary database; original data is read-only.")
        if callable(on_live_commit) and self._scoped_storage is not None:
            self._live_digest = self._snapshot_digest()
            self._live_commit = on_live_commit
            self.setWindowTitle("Live Title Editor")
            self.destination.setText("Confirmed edits are published to the active generated library immediately.")
            self.destination.setToolTip(str(source))
            self.transfer_notice.setText("Stable IDs and reviewed backups are preserved. Original data is never modified.")

    def _snapshot_digest(self):
        storage = self._scoped_storage
        path = storage.checked_target(storage.snapshot, storage.backups)
        return storage._fingerprint(path, storage._snapshot_id, "live editor",
            lambda: storage.checked_target(storage.snapshot, storage.backups))

    def refresh(self, selected_id=None):
        super().refresh(selected_id=selected_id)
        if self._live_commit is not None:
            digest = self._snapshot_digest()
            if digest != self._live_digest:
                # The edit itself has already been confirmed and backed up.
                # Publication must succeed before claiming a live change.
                if not self._live_commit(self):
                    raise ValueError("Edit retained in the isolated copy, but live publication was refused.")
                self._live_digest = digest

    def _after_write(self, result, label, selected_id=None):
        if self._live_commit is None:
            return super()._after_write(result, label, selected_id)
        try:
            self.refresh(selected_id=selected_id)
        except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
            self.status.setText(f"{label} retained locally, not published: {exc}")
            return
        self.status.setText(f"{label} saved to the active library." if result.changed
                            else f"{label}: no changes needed.")

    def _check_transfer_target(self, path, *, scoped_operation=None):
        if self._scoped_storage is not None:
            if scoped_operation not in {"transfer", "deletion", "restoration", "merge", "merge_recovery", "session_recovery"}:
                raise PermissionError("Advanced operations are not qualified for scoped generated title storage.")
            if self._sandbox_directory is not self._scoped_storage or not self.development_mode:
                raise PermissionError("A live scoped disposable editor session is required.")
            if Path(path) != self.service.database_path:
                raise PermissionError("Scoped operation target is not the isolated editing copy.")
            return (self._scoped_storage.checked_advanced_target(path, self.service.backup_directory),
                    self._scoped_storage.backups)
        directory = self._sandbox_directory
        if directory is None or not self.development_mode:
            raise PermissionError("A live disposable editor session is required.")
        root = Path(directory.name).resolve(strict=True)
        candidate = Path(path).resolve(strict=True)
        baseline = self._sandbox_baseline.resolve(strict=True)
        source = self._sandbox_source
        if (candidate != self._transfer_snapshot or candidate.parent != root
                or candidate != self.service.database_path.resolve(strict=True)
                or candidate == baseline or candidate == source
                or candidate.samefile(baseline)
                or (source.exists() and candidate.samefile(source))):
            raise PermissionError("Transfer target is not the isolated editing copy.")
        backup = self.service.backup_directory.resolve()
        if backup != root / "backups":
            raise PermissionError("Transfer backup must remain inside the disposable sandbox.")
        return candidate, backup

    def open_version_transfer(self):
        """Open only from the disposable sandbox; no production writer entry."""
        try:
            path, _ = self._check_transfer_target(self.service.database_path, scoped_operation="transfer")
            if self._transfer_dialog is not None:
                self._transfer_dialog.reject()
                self._transfer_dialog.deleteLater()
                self._transfer_dialog = None
            items = self.tree.selectedItems()
            gid = self._game_id()
            vid = (items[0].data(0, Qt.ItemDataRole.UserRole + 1)
                   if gid and items else None)
            self._transfer_dialog = SandboxVersionTransferDialog(self, path, gid, vid)
            self._transfer_dialog.show()
            return True
        except Exception as exc:
            QMessageBox.warning(self, "Transfer review unavailable", str(exc))
            return False

    def open_logical_game_merge(self):
        """Only a live disposable editor may create this review dialog."""
        try:
            path, _ = self._check_transfer_target(self.service.database_path, scoped_operation="merge")
            if self._merge_dialog is not None:
                self._merge_dialog.reject()
                self._merge_dialog.deleteLater()
                self._merge_dialog = None
            self._merge_dialog = SandboxLogicalGameMergeDialog(self, path, self._game_id())
            self._merge_dialog.show()
            return True
        except Exception as exc:
            QMessageBox.warning(self, "Merge review unavailable", str(exc))
            return False

    def _session_merge_rows(self, path, *, duplicate=False, distinct=False):
        candidate, _ = self._check_transfer_target(path, scoped_operation="merge_recovery")
        self.change_report()
        baseline = _read_snapshot(self._sandbox_baseline)["audits"]
        audits = _read_snapshot(candidate)["audits"]
        current = {aid: row for aid, row in audits.items() if aid not in baseline}
        if duplicate and distinct:
            raise ValueError("Choose a single merge operation type.")
        operation, inverse = (
            ("merge_distinct_editions", "recover_distinct_edition_merge") if distinct else
            ("merge_duplicate_versions", "recover_duplicate_version_merge") if duplicate else
            ("merge_logical_games", "recover_logical_game_merge")
        )
        reversed_ids = {json.loads(row[2])["merge_audit_id"] for row in current.values()
                        if row[0] == inverse}
        return {aid: row for aid, row in current.items()
                if row[0] == operation and aid not in reversed_ids}

    def _session_merge_choices(self, path, *, duplicate=False, distinct=False):
        rows = self._session_merge_rows(path, duplicate=duplicate, distinct=distinct)
        choices = []
        for aid, row in sorted(rows.items(), key=lambda item: (item[1][-1], item[0]), reverse=True):
            old = json.loads(row[2])
            games = dict(old["games"])
            source, survivor = old["retired_game_id"], old["survivor_game_id"]
            choices.append((aid, f"{games[source]} [{source}] → {games[survivor]} [{survivor}] — {aid}"))
        return tuple(choices)

    def _recovery_target(self, path, audit_id, *, duplicate=False, distinct=False):
        candidate, directory = self._check_transfer_target(path, scoped_operation="merge_recovery")
        row = self._session_merge_rows(candidate, duplicate=duplicate, distinct=distinct).get(audit_id)
        if row is None:
            raise PermissionError("Recovery requires an unreversed merge from this disposable session.")
        name = json.loads(row[2])["backup_filename"]
        if not isinstance(name, str) or not re.fullmatch(r"master_library\.pre_merge\.[0-9a-f]{32}\.sqlite3", name):
            raise ValueError("Invalid original merge backup name.")
        original = directory / name
        if self._scoped_storage is not None:
            self._scoped_storage.checked_operation_backup(original)
        # No external paths, symlink redirects, or hard links to source data.
        if original.is_symlink():
            raise PermissionError("Original backup must be an isolated sandbox file.")
        original = original.resolve(strict=True)
        if (original.parent != directory or not original.is_file()
                or original.samefile(candidate) or original.samefile(self._sandbox_baseline)
                or (self._sandbox_source.exists() and original.samefile(self._sandbox_source))):
            raise PermissionError("Original backup must be an isolated sandbox file.")
        return candidate, directory, original

    def _preview_merge_recovery(self, path, audit_id):
        candidate, _, original = self._recovery_target(path, audit_id)
        plan = preview_merge_recovery(candidate, original, audit_id)
        if self._scoped_storage is not None:
            self._scoped_storage.checked_advanced_target(candidate, self._scoped_storage.backups)
            self._scoped_storage.checked_operation_backup(original)
        return plan

    def _execute_reviewed_recovery(self, path, plan):
        candidate, directory, original = self._recovery_target(path, plan.merge_audit_id)
        if str(original) != plan.backup_path:
            raise PermissionError("Recovery review belongs to a different backup.")
        return execute_merge_recovery(candidate, directory, plan,
                                      confirmed=True, development_mode=True, **self._scoped_writer_options())

    def open_merge_recovery(self):
        try:
            path, _ = self._check_transfer_target(self.service.database_path, scoped_operation="merge_recovery")
            if self._recovery_dialog is not None:
                self._recovery_dialog.reject()
                self._recovery_dialog.deleteLater()
                self._recovery_dialog = None
            self._recovery_dialog = SandboxMergeRecoveryDialog(self, path)
            self._recovery_dialog.show()
            return True
        except Exception as exc:
            QMessageBox.warning(self, "Recovery review unavailable", str(exc))
            return False

    def _refresh_after_recovery(self, result):
        message = f"Temporary merge recovery saved. Backup: {result.backup_path}"
        try:
            self.refresh(selected_id=result.restored_game_id)
            if self._change_review_dialog is not None and self._change_review_dialog.isVisible():
                if not self.show_change_review():
                    raise RuntimeError("Sandbox change comparison unavailable.")
        except Exception as exc:
            self.status.setText(message + " Refresh failed; review again before editing.")
            QMessageBox.warning(self, "Recovery saved; display refresh failed", str(exc))
            return
        self.status.setText(message)

    def _open_record_dialog(self, attr, cls, *args):
        try:
            path, _ = self._check_transfer_target(self.service.database_path, scoped_operation={
                "_deletion_dialog": "deletion", "_restoration_dialog": "restoration",
                "_duplicate_dialog": "merge", "_distinct_dialog": "merge",
                "_duplicate_recovery_dialog": "merge_recovery", "_distinct_recovery_dialog": "merge_recovery",
                "_session_recovery_dialog": "session_recovery"}.get(attr))
            self.change_report()
            prior = getattr(self, attr)
            if prior is not None:
                prior.reject()
                prior.deleteLater()
                setattr(self, attr, None)
            dialog = cls(self, path, *args)
            setattr(self, attr, dialog)
            dialog.show()
            return True
        except Exception as exc:
            QMessageBox.warning(self, "Record review unavailable", str(exc))
            return False

    def open_record_deletion(self):
        return self._open_record_dialog("_deletion_dialog", SandboxRecordDeletionDialog, self._game_id())

    def open_record_restoration(self):
        return self._open_record_dialog("_restoration_dialog", SandboxRecordRestorationDialog)

    def _execute_reviewed_deletion(self, path, plan):
        candidate, directory = self._check_transfer_target(path, scoped_operation="deletion")
        self.change_report()
        return execute_record_deletion(candidate, directory, plan, confirmed=True, development_mode=True,
                                       **self._scoped_writer_options())

    def _session_deletion_rows(self, path):
        candidate, _ = self._check_transfer_target(path, scoped_operation="restoration")
        self.change_report()
        baseline = _read_snapshot(self._sandbox_baseline)["audits"]
        current = {aid: row for aid, row in _read_snapshot(candidate)["audits"].items() if aid not in baseline}
        restored = {json.loads(row[2])["deletion_audit_id"] for row in current.values()
                    if row[0] == "restore_library_records"}
        return {aid: row for aid, row in current.items()
                if row[0] == "delete_library_records" and aid not in restored}

    def _session_deletion_choices(self, path):
        choices = []
        for aid, row in sorted(self._session_deletion_rows(path).items(),
                               key=lambda item: (item[1][-1], item[0]), reverse=True):
            old = json.loads(row[2])
            gid, title = old["games"][0]
            vid = old["version_id"]
            scope = "whole game" if vid is None else next(
                f"{r[2]} / {r[3] or 'base edition'} [{vid}]" for r in old["game_versions"] if r[0] == vid)
            choices.append((aid, f"{title} [{gid}] — {scope} — {aid}"))
        return tuple(choices)

    def _restoration_target(self, path, audit_id):
        candidate, directory = self._check_transfer_target(path, scoped_operation="restoration")
        row = self._session_deletion_rows(candidate).get(audit_id)
        if row is None:
            raise PermissionError("Restoration requires an unrestored deletion from this disposable session.")
        name = json.loads(row[2])["backup_filename"]
        if not isinstance(name, str) or not re.fullmatch(r"master_library\.pre_deletion\.[0-9a-f]{32}\.sqlite3", name):
            raise ValueError("Invalid original deletion backup name.")
        original = directory / name
        if self._scoped_storage is not None:
            self._scoped_storage.checked_operation_backup(original)
        if original.is_symlink():
            raise PermissionError("Original backup must be an isolated sandbox file.")
        original = original.resolve(strict=True)
        if (original.parent != directory or not original.is_file()
                or original.samefile(candidate) or original.samefile(self._sandbox_baseline)
                or (self._sandbox_source.exists() and original.samefile(self._sandbox_source))):
            raise PermissionError("Original backup must be an isolated sandbox file.")
        return candidate, directory, original

    def _preview_record_restoration(self, path, audit_id):
        candidate, _, original = self._restoration_target(path, audit_id)
        plan = preview_record_restoration(candidate, original, audit_id)
        if self._scoped_storage is not None:
            self._scoped_storage.checked_advanced_target(candidate, self._scoped_storage.backups)
            self._scoped_storage.checked_operation_backup(original)
        return plan

    def _execute_reviewed_restoration(self, path, plan):
        candidate, directory, original = self._restoration_target(path, plan.deletion_audit_id)
        if str(original) != plan.backup_path:
            raise PermissionError("Restoration review belongs to a different backup.")
        return execute_record_restoration(candidate, directory, plan, confirmed=True, development_mode=True,
                                          **self._scoped_writer_options())

    def _refresh_after_record_operation(self, result, action):
        message = f"Temporary record {action.lower()} saved. Backup: {result.backup_path}"
        try:
            self.refresh(selected_id=result.game_id)
            if self._change_review_dialog is not None and self._change_review_dialog.isVisible():
                if not self.show_change_review():
                    raise RuntimeError("Sandbox change comparison unavailable.")
        except Exception as exc:
            self.status.setText(message + " Refresh failed; review again before editing.")
            QMessageBox.warning(self, f"{action} saved; display refresh failed", str(exc))
            return
        self.status.setText(message)

    def open_duplicate_merge(self):
        return self._open_record_dialog("_duplicate_dialog", SandboxDuplicateMergeDialog, self._game_id())

    def open_duplicate_recovery(self):
        return self._open_record_dialog("_duplicate_recovery_dialog", SandboxDuplicateRecoveryDialog)

    def _execute_reviewed_duplicate_merge(self, path, plan):
        candidate, directory = self._check_transfer_target(path, scoped_operation="merge")
        self.change_report()
        return execute_duplicate_merge(candidate, directory, plan, confirmed=True, development_mode=True, **self._scoped_writer_options())

    def _preview_duplicate_recovery(self, path, audit_id):
        candidate, _, original = self._recovery_target(path, audit_id, duplicate=True)
        plan = preview_duplicate_recovery(candidate, original, audit_id)
        if self._scoped_storage is not None:
            self._scoped_storage.checked_advanced_target(candidate, self._scoped_storage.backups)
            self._scoped_storage.checked_operation_backup(original)
        return plan

    def _execute_reviewed_duplicate_recovery(self, path, plan):
        candidate, directory, original = self._recovery_target(path, plan.merge_audit_id, duplicate=True)
        if str(original) != plan.backup_path:
            raise PermissionError("Recovery review belongs to a different backup.")
        return execute_duplicate_recovery(candidate, directory, plan, confirmed=True, development_mode=True,
                                          **self._scoped_writer_options())

    def open_session_recovery(self):
        return self._open_record_dialog("_session_recovery_dialog", SandboxSessionRecoveryDialog)

    def _session_recovery_history(self, path):
        candidate, _ = self._check_transfer_target(path, scoped_operation="session_recovery")
        history = session_recovery_history(self._sandbox_baseline, candidate)
        if self._scoped_storage is not None:
            self._scoped_storage.checked_advanced_target(candidate, self._scoped_storage.backups)
        return history

    def _require_current_recovery_entry(self, path, entry):
        if type(entry) is not SessionRecoveryEntry or not entry.reviewable:
            raise PermissionError("Select a supported, unreversed session operation.")
        current = next((item for item in self._session_recovery_history(path)
                        if item.audit_id == entry.audit_id), None)
        if current != entry:
            raise ValueError("Session history changed; refresh recovery history and review again.")

    def _preview_session_recovery(self, path, entry):
        self._require_current_recovery_entry(path, entry)
        review = {
            "merge_logical_games": self._preview_merge_recovery,
            "merge_duplicate_versions": self._preview_duplicate_recovery,
            "merge_distinct_editions": self._preview_distinct_recovery,
            "delete_library_records": self._preview_record_restoration,
        }.get(entry.operation)
        if review is None:
            raise PermissionError("No supported selective reversal for this operation.")
        return SessionRecoveryReview(entry, review(path, entry.audit_id))

    def _execute_reviewed_session_recovery(self, path, review):
        if type(review) is not SessionRecoveryReview:
            raise TypeError("An explicit session recovery review is required.")
        entry, plan = review.entry, review.plan
        self._require_current_recovery_entry(path, entry)
        execute = {
            "merge_logical_games": self._execute_reviewed_recovery,
            "merge_duplicate_versions": self._execute_reviewed_duplicate_recovery,
            "merge_distinct_editions": self._execute_reviewed_distinct_recovery,
            "delete_library_records": self._execute_reviewed_restoration,
        }.get(entry.operation)
        if execute is None:
            raise PermissionError("No supported selective reversal for this operation.")
        linked = getattr(plan, "deletion_audit_id", None) if entry.operation == "delete_library_records" else getattr(plan, "merge_audit_id", None)
        if linked != entry.audit_id:
            raise ValueError("Recovery review belongs to a different recorded operation.")
        # Never replace a stale review with a fresh one at confirmation.
        return execute(path, plan)

    def open_distinct_merge(self):
        return self._open_record_dialog("_distinct_dialog", SandboxDistinctEditionMergeDialog, self._game_id())

    def open_distinct_recovery(self):
        return self._open_record_dialog("_distinct_recovery_dialog", SandboxDistinctEditionRecoveryDialog)

    def _execute_reviewed_distinct_merge(self, path, plan):
        candidate, directory = self._check_transfer_target(path, scoped_operation="merge")
        self.change_report()
        return execute_distinct_edition_merge(candidate, directory, plan,
                                              confirmed=True, development_mode=True, **self._scoped_writer_options())

    def _preview_distinct_recovery(self, path, audit_id):
        candidate, _, original = self._recovery_target(path, audit_id, distinct=True)
        plan = preview_distinct_edition_recovery(candidate, original, audit_id)
        if self._scoped_storage is not None:
            self._scoped_storage.checked_advanced_target(candidate, self._scoped_storage.backups)
            self._scoped_storage.checked_operation_backup(original)
        return plan

    def _execute_reviewed_distinct_recovery(self, path, plan):
        candidate, directory, original = self._recovery_target(path, plan.merge_audit_id, distinct=True)
        if str(original) != plan.backup_path:
            raise PermissionError("Recovery review belongs to a different backup.")
        return execute_distinct_edition_recovery(candidate, directory, plan,
                                                 confirmed=True, development_mode=True, **self._scoped_writer_options())

    def _execute_reviewed_merge(self, path, plan):
        candidate, backup = self._check_transfer_target(path, scoped_operation="merge")
        self.change_report()
        return execute_logical_game_merge(candidate, backup, plan, confirmed=True, development_mode=True, **self._scoped_writer_options())

    def _refresh_after_merge(self, result):
        message = f"Temporary logical-game merge saved. Backup: {result.backup_path}"
        try:
            self.refresh(selected_id=result.survivor_game_id)
            if self._change_review_dialog is not None and self._change_review_dialog.isVisible():
                if not self.show_change_review():
                    raise RuntimeError("Sandbox change comparison unavailable.")
        except Exception as exc:
            self.status.setText(message + " Refresh failed; review again before editing.")
            QMessageBox.warning(self, "Merge saved; display refresh failed", str(exc))
            return
        self.status.setText(message)

    def _scoped_writer_options(self):
        return {} if self._scoped_storage is None else {"storage_context": self._scoped_storage}

    def _execute_reviewed_transfer(self, path, plan):
        candidate, backup = self._check_transfer_target(path, scoped_operation="transfer")
        # Refuse execution if the temporary copy already has unaccounted edits.
        self.change_report()
        return execute_version_transfer(
            candidate, backup, plan, confirmed=True, development_mode=True,
            **self._scoped_writer_options(),
        )

    def _refresh_after_transfer(self, result):
        message = f"Temporary version transfer saved. Backup: {result.backup_path}"
        try:
            self.refresh(selected_id=result.destination_game_id)
            if self._change_review_dialog is not None and self._change_review_dialog.isVisible():
                if not self.show_change_review():
                    raise RuntimeError("Sandbox change comparison unavailable.")
        except Exception as exc:
            self.status.setText(message + " Refresh failed; review again before editing.")
            QMessageBox.warning(self, "Transfer saved; display refresh failed", str(exc))
            return
        self.status.setText(message)

    def change_report(self):
        """Return a read-only net comparison; never access the original DB."""
        return summarize_sandbox_changes(
            self._sandbox_baseline, self.service.checked_database()
        )

    def show_change_review(self):
        """Present a scrollable informational report, never a write action."""
        try:
            content = self.change_report().as_text()
        except Exception as exc:
            QMessageBox.warning(
                self, "Sandbox comparison unavailable",
                f"Could not safely compare the temporary copies: {exc}"
            )
            return False
        if self._change_review_dialog is None:
            dialog = QDialog(self)
            dialog.setWindowTitle("Temporary Sandbox — Review Session Changes")
            dialog.resize(770, 510)
            layout = QVBoxLayout(dialog)
            notice = QLabel(
                "READ-ONLY REVIEW — all edits remain temporary. "
                "This window cannot save back to the source."
            )
            notice.setWordWrap(True)
            layout.addWidget(notice)
            display = QPlainTextEdit()
            display.setObjectName("sandboxChangeDetails")
            display.setReadOnly(True)
            layout.addWidget(display)
            refresh = QPushButton("Refresh Comparison")
            refresh.clicked.connect(self.show_change_review)
            layout.addWidget(refresh)
            close = QPushButton("Close Review")
            close.clicked.connect(dialog.close)
            layout.addWidget(close)
            self._change_review_dialog = dialog
            self._change_review_text = display
        self._change_review_text.setPlainText(content)
        self._change_review_dialog.show()
        self._change_review_dialog.raise_()
        self._change_review_dialog.activateWindow()
        return True

    def closeEvent(self, event):
        super().closeEvent(event)
        if not event.isAccepted():
            return

        for name in ("_transfer_dialog", "_merge_dialog", "_recovery_dialog",
                     "_deletion_dialog", "_restoration_dialog", "_duplicate_dialog", "_duplicate_recovery_dialog",
                     "_distinct_dialog", "_distinct_recovery_dialog", "_session_recovery_dialog"):
            dialog = getattr(self, name, None)
            if dialog is not None:
                dialog.reject()
        directory = getattr(self, "_sandbox_directory", None)
        self._sandbox_directory = None
        callback = getattr(self, "_sandbox_closed_callback", None)
        self._sandbox_closed_callback = None
        try:
            if directory is not None:
                unpublished = False
                if self._live_commit is not None:
                    try:
                        unpublished = self._snapshot_digest() != self._live_digest
                    except (OSError, RuntimeError, ValueError, sqlite3.Error):
                        unpublished = True
                if unpublished:
                    self.retained_scoped_directory = directory.owned.path
                    print(f"Retained unpublished title edits: {self.retained_scoped_directory}", flush=True)
                else:
                    directory.cleanup()
                retained = getattr(directory, "retained_directory", None)
                if retained is not None:
                    self.retained_scoped_directory = retained
                    print(f"Retained scoped title sandbox evidence: {retained}", flush=True)
        except OSError as exc:
            # Do not falsely claim cleanup succeeded when Windows has locked
            # a temporary file. The source library is still never written.
            warnings.warn(
                f"Could not remove temporary editor sandbox {directory.name}: {exc}",
                RuntimeWarning,
                stacklevel=2,
            )
        finally:
            if callback is not None:
                callback(self)
