"""Explicit live application editor, reusing confirmed advanced operation controllers."""
from dataclasses import dataclass
from PySide6.QtWidgets import QLabel
from .editor_sandbox import DisposableTitleEditorPanel
from .editor_view import TitleEditorPanel
from .application_title_storage import ApplicationTitleStorage
from .session_recovery import session_recovery_history


@dataclass(frozen=True)
class ApplicationSessionReport:
    entries: tuple

    def as_text(self):
        return ("APPLICATION LIBRARY - READ-ONLY EDIT HISTORY\n"
                "Confirmed operations are saved to the live library; backups are retained.\n\n"
                + ("\n\n".join(entry.as_text() for entry in self.entries)
                   if self.entries else "No editor operations recorded in this session."))


class ApplicationTitleEditorPanel(DisposableTitleEditorPanel):
    def __init__(self, layout, *, on_changed, session, on_manual_changed=None, application_storage=None):
        if application_storage is None:
            application_storage = ApplicationTitleStorage(layout, session=session, resume=True)
        elif (type(application_storage) is not ApplicationTitleStorage
              or application_storage.layout!=layout or application_storage.session is not session):
            raise ValueError("Exact application title storage and session required")
        self._application_storage=application_storage
        self._application_changed = on_changed
        self._application_manual_changed = on_manual_changed
        super().__init__(self._application_storage.database, compact_workspace=True,
                         application_storage=self._application_storage)
        self.setObjectName("applicationTitleEditor")
        self.setWindowTitle("Title Editor")
        from .manual_library_controls import ManualLibraryControls
        from PySide6.QtCore import Qt
        self.manual_controls=ManualLibraryControls(self,lambda:self._application_storage.database,
            lambda:self._application_storage,self._manual_changed)
        self.search_row.addWidget(self.manual_controls.add_button)
        self.manual_controls.attach(self.tree,lambda item:(
            item.data(0,Qt.ItemDataRole.UserRole),item.data(0,Qt.ItemDataRole.UserRole+1)))
        self.destination.setText("Confirmed changes are saved to this application library; validated backups are retained.")
        self.destination.setToolTip(str(self._application_storage.database))
        self.transfer_notice.setText("Confirm each edit. Game files are never removed; moved versions may need artwork review.")
        self.review_changes_button.setText("Review Edit History...")
        for button in (self.transfer_button, self.merge_button, self.recovery_button,
                       self.restoration_button, self.duplicate_button, self.duplicate_recovery_button,
                       self.distinct_button, self.distinct_recovery_button, self.session_recovery_button,
                       self.review_changes_button):
            button.setToolTip("Review and confirm changes to the live application library.")

    def _manual_changed(self,gid):
        if self._application_manual_changed is not None:
            self._application_manual_changed(gid)
        else:
            self.refresh(selected_id=gid[0] if isinstance(gid,tuple) else gid)
            self._application_changed()

    def _after_write(self, result, label, selected_id=None):
        from .editor_rename import EditorResult
        if isinstance(result, EditorResult) and result.changed and selected_id and self._application_manual_changed is not None:
            try:
                self._application_manual_changed(selected_id)
                self.status.setText(f"{label} saved. Backup: {result.backup_path}")
            except Exception as exc:
                from PySide6.QtWidgets import QMessageBox
                self.status.setText(f"{label} saved; display refresh failed.")
                QMessageBox.warning(self, "Saved; display refresh failed", str(exc))
            return
        TitleEditorPanel._after_write(self, result, label, selected_id)
        if result.changed:
            self._application_changed()

    def _session_recovery_history(self, path):
        candidate, _ = self._check_transfer_target(path, scoped_operation="session_recovery")
        baseline = self._application_storage.checked_baseline()
        entries = session_recovery_history(baseline, candidate, application_owned=True)
        self._application_storage.checked_advanced_target(candidate, self._application_storage.backups)
        return entries

    def change_report(self):
        return ApplicationSessionReport(self._session_recovery_history(self.service.database_path))

    def show_change_review(self):
        result = super().show_change_review()
        if result:
            self._change_review_dialog.setWindowTitle("Application Library - Edit History")
            for label in self._change_review_dialog.findChildren(QLabel):
                label.setText("Read-only review of confirmed live edits. Validated backups are retained.")
        return result

    def _notify_advanced_write(self):
        self.status.setText(self.status.text().replace("Temporary ", ""))
        self._application_changed()

    def _refresh_after_transfer(self, result):
        super()._refresh_after_transfer(result)
        self._notify_advanced_write()

    def _refresh_after_merge(self, result):
        super()._refresh_after_merge(result)
        self._notify_advanced_write()

    def _refresh_after_recovery(self, result):
        super()._refresh_after_recovery(result)
        self._notify_advanced_write()

    def _refresh_after_record_operation(self, result, action):
        super()._refresh_after_record_operation(result, action)
        self._notify_advanced_write()
