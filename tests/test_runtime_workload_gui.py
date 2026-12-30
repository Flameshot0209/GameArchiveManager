"""Actual gate-bound generated library GUI refuses and retries shared work."""
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("mode", ["standard", "portable"])
def test_gate_bound_generated_library_actions(tmp_path, mode):
    code = r"""
from pathlib import Path
import sys
from unittest.mock import patch
from PySide6.QtWidgets import QApplication, QDialog, QInputDialog, QMessageBox
from game_archive_manager.app import MainWindow
from game_archive_manager.core.runtime_run import RuntimeFixtureRun
from game_archive_manager.core.runtime_workload_gate import RuntimeWorkloadGate
from game_archive_manager.library.generated_import_recovery_view import GeneratedImportRecoveryDialog
from game_archive_manager.library.generated_output_inventory_view import GeneratedOutputInventoryDialog
from game_archive_manager.library.generated_spreadsheet_export import verify_generated_export
from test_generated_import_recovery import fixture, files
OPT = dict(development_mode=True, confirmed=True)
root = Path(sys.argv[1])
p, review, source, scope, draft = fixture(root, sys.argv[2])
scope.execute(draft, confirmed=True)
runtime = p.run.runtime
gate = RuntimeWorkloadGate.create(runtime, **OPT)
run = RuntimeFixtureRun.create(runtime, **OPT)
app = QApplication([])
window = MainWindow(generated_library_runtime_run=run, generated_library_resource_gate=gate)
panel = window.generated_library_view.connected_panel
window.show()
assert panel.create_development_library()
before = panel.library_path.read_bytes(), p.path.read_bytes(), source.read_bytes()
anchor = scope.recovery_receipt.anchor_path
def evidence():
    return (files(runtime.checked_path("logs")), set(run.directory.iterdir()))
prior = evidence()
with patch.object(QInputDialog, "getItem", return_value=("CSV (.csv)", True)), patch.object(
    QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), patch.object(
    QMessageBox, "information"):
    with gate.hold("download", **OPT):
        assert not panel.open_generated_export()
        assert "refused" in panel.connection_status.text().lower()
        assert evidence() == prior
    assert panel.open_generated_export()
export_receipt, = runtime.checked_path("logs").glob("gam-library-export-*.json")
assert verify_generated_export(runtime, export_receipt)["result"]["file_type"] == "csv"
def exercise_inventory(dialog):
    for i in range(dialog.receipt.count()):
        candidate = dialog.receipt.itemData(i)
        if candidate is not None and candidate.path == export_receipt:
            dialog.receipt.setCurrentIndex(i)
            break
    else:
        raise AssertionError("Export receipt missing")
    with gate.hold("import", **OPT):
        assert not dialog.verify()
        assert dialog.last_verified is None and "refused" in dialog.result.toPlainText().lower()
    assert dialog.verify(), dialog.result.toPlainText()
    dialog.reject()
    return QDialog.DialogCode.Rejected
def exercise_recovery(dialog):
    dialog.receipt.setCurrentIndex(1)
    assert dialog.receipt.currentData() == anchor
    prior = evidence()
    dialog.stopped.setChecked(True)
    with gate.hold("extraction", **OPT):
        assert not dialog.inspect()
        assert dialog.last_report is None
        assert evidence() == prior
    dialog.stopped.setChecked(True)
    assert dialog.inspect(), dialog.result.toPlainText()
    assert dialog.last_report["status"] == "committed"
    dialog.stopped.setChecked(True)
    with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
        with gate.hold("download", **OPT):
            assert not dialog.restore()
            assert not dialog.stopped.isChecked()
        dialog.stopped.setChecked(True)
        assert dialog.inspect(), dialog.result.toPlainText()
        dialog.stopped.setChecked(True)
        assert dialog.restore(), dialog.result.toPlainText()
    with patch.object(GeneratedOutputInventoryDialog, "exec", exercise_inventory):
        dialog.open_output_inventory()
    dialog.reject()
    return QDialog.DialogCode.Rejected
with patch.object(GeneratedImportRecoveryDialog, "exec", exercise_recovery):
    assert panel.open_generated_import_recovery()
assert (panel.library_path.read_bytes(), p.path.read_bytes(), source.read_bytes()) == before
window.close()
scope.cleanup()
review.cleanup()
print("GATED_GUI_OK", flush=True)
"""
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent) + os.pathsep + env.get("PYTHONPATH", "")
    result = subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path), mode],
                            env=env, capture_output=True, text=True, timeout=180)
    assert result.returncode == 0 and "GATED_GUI_OK" in result.stdout, result.stdout + result.stderr
