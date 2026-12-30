"""Explicit generated restart inspection and separate pre-import copy; no adoption."""
from pathlib import Path
import sqlite3

from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QLabel, QMessageBox, QPlainTextEdit, QPushButton, QVBoxLayout,
)

from ..core.runtime_root import RuntimeRoot
from ..core.runtime_workload_gate import RuntimeWorkloadGate
from .generated_import_recovery import (
    LOG_RE, inspect_interrupted_import, restore_generated_import_backup,
)

_MESSAGES = {
    "pre_import_state": "No committed import detected — recovered copy matches the pre-import state.",
    "committed": "Committed import detected — recovered copy matches the prepared post-import state.",
    "completed_no_op": "Confirmed no-op — no library change was necessary.",
    "cleanup_started": "Verified cleanup had started. Some evidence may already be gone; no restore attempted.",
    "uncertain": "Outcome uncertain — evidence retained. Do not assume success or retry automatically.",
}


def candidate_anchors(runtime):
    if type(runtime) is not RuntimeRoot:
        raise ValueError("Exact generated runtime required.")
    directory = runtime.checked_path("logs")
    candidates = []
    for path in directory.iterdir():
        if LOG_RE.fullmatch(path.name):
            candidates.append(path)
            if len(candidates) > 128:
                raise ValueError("Too many generated import receipt candidates; manual review required.")
    runtime.checked_path("logs")
    return tuple(sorted(candidates))


class GeneratedImportRecoveryDialog(QDialog):
    def __init__(self, runtime, parent=None, *, resource_gate=None):
        super().__init__(parent)
        if type(runtime) is not RuntimeRoot:
            raise ValueError("Exact generated runtime required.")
        if resource_gate is not None:
            if type(resource_gate) is not RuntimeWorkloadGate:
                raise ValueError("Exact generated workload gate required.")
            resource_gate.require_runtime(runtime)
        self.runtime = runtime
        self._resource_gate = resource_gate
        self.setWindowTitle("Inspect Interrupted Generated Import")
        self.resize(780, 480)
        layout = QVBoxLayout(self)
        notice = QLabel(
            "Select an independent receipt from this generated runtime's logs. "
            "Only inspect after the previous application/writer has stopped. A cooperating active import or cleanup blocks inspection. "
            "Inspection uses an isolated copy. Eligible sealed backups can be copied into a new generated folder; "
            "no original database, journal, backup, or source is replaced or changed.")
        notice.setWordWrap(True)
        layout.addWidget(notice)
        self.receipt = QComboBox()
        self.receipt.addItem("Select a recovery receipt...", None)
        for path in candidate_anchors(runtime):
            self.receipt.addItem(path.name, path)
        layout.addWidget(self.receipt)
        self.stopped = QCheckBox("I confirm the previous import and all writers to its target have stopped.")
        layout.addWidget(self.stopped)
        self.inspect_button = QPushButton("Inspect Retained Evidence")
        self.inspect_button.setEnabled(False)
        layout.addWidget(self.inspect_button)
        self.restore_button = QPushButton("Create Verified Pre-Import Copy")
        self.restore_button.setEnabled(False)
        layout.addWidget(self.restore_button)
        self.output_inventory_button = QPushButton("Review Generated Copies and Exports...")
        layout.addWidget(self.output_inventory_button)
        self.result = QPlainTextEdit()
        self.result.setReadOnly(True)
        layout.addWidget(self.result, 1)
        close = QPushButton("Close Inspection")
        close.clicked.connect(self.reject)
        layout.addWidget(close)
        self.last_report = None
        self.receipt.currentIndexChanged.connect(self._invalidate)
        self.stopped.toggled.connect(self._update)
        self.inspect_button.clicked.connect(self.inspect)
        self.restore_button.clicked.connect(self.restore)
        self.output_inventory_button.clicked.connect(self.open_output_inventory)

    def _invalidate(self, *_):
        self.stopped.setChecked(False)
        self.result.clear()
        self.last_report = None
        self._update()

    def _update(self, *_):
        enabled = self.stopped.isChecked() and isinstance(self.receipt.currentData(), Path)
        self.inspect_button.setEnabled(enabled)
        self.restore_button.setEnabled(bool(enabled and self.last_report
                                             and self.last_report.get("backup_restore_evidence_sha256")))

    def inspect(self):
        path = self.receipt.currentData()
        if not self.stopped.isChecked() or not isinstance(path, Path):
            return False
        self.last_report = None
        try:
            self.last_report = inspect_interrupted_import(
                self.runtime, path, development_mode=True, confirmed=True, writes_stopped=True,
                resource_gate=self._resource_gate)
            result = self.last_report
            self.result.setPlainText(
                _MESSAGES[result["status"]] + "\n\n"
                + f"Retained original directory: {result['original_directory']}\n"
                + f"Inspection copy: {result['inspection_copy'] or 'Not retained'}\n\n"
                + "Original evidence was not restored, deleted, or resumed."
                + ("\n\nA sealed backup is eligible for a separate verified pre-import copy. "
                   "Confirm stopped writers again to enable it."
                   if result.get("backup_restore_evidence_sha256") else ""))
            return True
        except (ValueError, PermissionError, OSError, RuntimeError, sqlite3.Error) as exc:
            self.result.setPlainText(f"Recovery inspection refused: {exc}\nOriginal evidence retained. No restore attempted.")
            return False
        finally:
            # Every subsequent inspection requires a fresh stopped-write confirmation.
            self.stopped.setChecked(False)


    def restore(self):
        path = self.receipt.currentData()
        fingerprint = (self.last_report or {}).get("backup_restore_evidence_sha256")
        if not self.stopped.isChecked() or not isinstance(path, Path) or not fingerprint:
            return False
        try:
            if QMessageBox.question(
                self, "Create separate pre-import copy?",
                "Copy the verified sealed backup to a new generated folder? "
                "The retained import, original library, and source will not be replaced. "
                "This does not resume an import or adopt the copy into the library.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return False
            output, receipt = restore_generated_import_backup(
                self.runtime, path, fingerprint, development_mode=True, confirmed=True, writes_stopped=True,
                resource_gate=self._resource_gate)
            self.result.appendPlainText(f"\nVerified pre-import copy: {output}\nCompletion receipt: {receipt}"
                                        "\nOriginal files unchanged; copy not adopted.")
            self.last_report = None
            return True
        except (ValueError, PermissionError, OSError, RuntimeError, sqlite3.Error) as exc:
            self.last_report = None
            self.result.appendPlainText(f"\nBackup copy refused: {exc}\nOriginal evidence retained; no adoption.")
            return False
        finally:
            self.stopped.setChecked(False)
            self._update()


    def open_output_inventory(self):
        from .generated_output_inventory_view import GeneratedOutputInventoryDialog
        try:
            dialog = GeneratedOutputInventoryDialog(self.runtime, self, resource_gate=self._resource_gate)
        except (ValueError, PermissionError, OSError, RuntimeError) as exc:
            self.result.setPlainText(f"Output inventory refused: {exc}\nRetain evidence.")
            self.last_report = None
            self._update()
            return
        dialog.exec()
        dialog.deleteLater()
        # Any prior inspection must be refreshed before another copy action.
        self._invalidate()
