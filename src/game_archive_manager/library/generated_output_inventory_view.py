"""Generated output evidence review: discover first, verify one selected receipt."""
from PySide6.QtWidgets import (
    QComboBox, QDialog, QLabel, QPlainTextEdit, QPushButton, QVBoxLayout,
)

from ..core.runtime_root import RuntimeRoot
from ..core.runtime_workload_gate import RuntimeWorkloadGate, optional_workload_admission
from .generated_output_inventory import inventory_generated_outputs, verify_inventory_receipt

_LABELS = {
    "backup_copy": "Pre-import backup copy",
    "spreadsheet_export": "Spreadsheet export",
}
_STATUSES = {
    "receipt_candidate": "Receipt candidate (not yet verified)",
    "no_linked_receipt": "No linked receipt — may be active, incomplete or unfamiliar; retain",
    "ambiguous_receipts": "Multiple receipt candidates — retain for review",
    "unreadable_path": "Unreadable or unfamiliar candidate path — retain",
}


class GeneratedOutputInventoryDialog(QDialog):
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
        self.setWindowTitle("Generated Output Evidence")
        self.resize(840, 570)
        layout = QVBoxLayout(self)
        notice = QLabel(
            "Review generated pre-import copies and spreadsheet exports in this runtime. "
            "Names and receipt metadata are not proof of completion. Select a receipt to verify its exact output. "
            "Unlinked folders may belong to active, interrupted or unfamiliar work. No cleanup, adoption or resume is performed.")
        notice.setWordWrap(True)
        layout.addWidget(notice)
        self.refresh_button = QPushButton("Refresh Evidence Inventory")
        layout.addWidget(self.refresh_button)
        self.inventory_text = QPlainTextEdit()
        self.inventory_text.setReadOnly(True)
        layout.addWidget(self.inventory_text, 2)
        self.receipt = QComboBox()
        layout.addWidget(self.receipt)
        self.verify_button = QPushButton("Verify Selected Output")
        self.verify_button.setEnabled(False)
        layout.addWidget(self.verify_button)
        self.result = QPlainTextEdit()
        self.result.setReadOnly(True)
        layout.addWidget(self.result, 1)
        close = QPushButton("Close")
        close.clicked.connect(self.reject)
        layout.addWidget(close)
        self.last_inventory = None
        self.last_verified = None
        self.refresh_button.clicked.connect(self.refresh)
        self.receipt.currentIndexChanged.connect(self._selection_changed)
        self.verify_button.clicked.connect(self.verify)
        self.refresh()

    def _selection_changed(self, *_):
        self.last_verified = None
        self.result.clear()
        candidate = self.receipt.currentData()
        self.verify_button.setEnabled(bool(candidate and candidate.folder is not None))

    def refresh(self):
        self.last_inventory = None
        self.last_verified = None
        self.receipt.clear()
        self.receipt.addItem("Select an output receipt...", None)
        self.inventory_text.clear()
        self.result.clear()
        self.verify_button.setEnabled(False)
        try:
            report = inventory_generated_outputs(self.runtime, development_mode=True, confirmed=True)
            self.last_inventory = report
            lines = [f"Receipt candidates: {len(report.receipts)}", f"Output folder candidates: {len(report.folders)}"]
            for item in report.receipts:
                lines.append(f"\n{_LABELS[item.kind]} receipt: {item.path}\n{item.detail}")
                self.receipt.addItem(f"{_LABELS[item.kind]} — {item.path.name}", item)
            for item in report.folders:
                lines.append(f"\n{_LABELS[item.kind]} folder: {item.path}\n{_STATUSES[item.status]}")
            for path in report.unreadable_runs:
                lines.append(f"\nUnreadable generated run candidate (not scanned): {path}")
            self.inventory_text.setPlainText("\n".join(lines))
            return True
        except (ValueError, PermissionError, OSError, RuntimeError) as exc:
            self.inventory_text.setPlainText(f"Inventory refused: {exc}\nRetain all evidence; no files were changed.")
            return False

    def verify(self):
        candidate = self.receipt.currentData()
        if candidate is None or candidate.folder is None:
            return False
        self.last_verified = None
        self.result.clear()
        try:
            with optional_workload_admission(self.runtime, self._resource_gate, "verification",
                                             development_mode=True, confirmed=True):
                self.last_verified = verify_inventory_receipt(
                    self.runtime, candidate.kind, candidate.path, development_mode=True, confirmed=True)
            result = self.last_verified
            self.result.setPlainText(
                f"Verified {_LABELS[result.kind].lower()}: {result.path}\n"
                f"Size: {result.size:,} bytes\nReceipt: {result.receipt}\n"
                "Verified at this observation only. Output not adopted; original evidence unchanged.")
            return True
        except (ValueError, PermissionError, OSError, RuntimeError) as exc:
            self.result.setPlainText(f"Verification refused: {exc}\nRetain evidence and refresh inventory.")
            return False
