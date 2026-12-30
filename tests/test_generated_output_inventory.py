"""Scoped metadata inventory; exact explicit verification never adopts output."""
from pathlib import Path
from uuid import uuid4
import os
import subprocess
import sys

import pytest

from game_archive_manager.core.runtime_root import RuntimeConfig, RuntimeRoot
from game_archive_manager.core.runtime_run import RuntimeFixtureRun
from game_archive_manager.library import generated_output_inventory as inventory
from game_archive_manager.library.generated_import_recovery import (
    RESTORE_PREFIX, inspect_interrupted_import, restore_generated_import_backup,
)
from game_archive_manager.library.generated_spreadsheet_export import export_generated_library
from test_generated_import_execution import setup
from test_generated_import_recovery import fixture, files

OPT = dict(development_mode=True, confirmed=True)
STOPPED = dict(OPT, writes_stopped=True)
EXPORT_PREFIX = "gam-library-export-"


def scope(tmp_path):
    root = RuntimeRoot.create(tmp_path / "runtime", RuntimeConfig("portable", "conservative"), **OPT)
    return root, RuntimeFixtureRun.create(root, **OPT)


@pytest.mark.parametrize("mode", ["standard", "portable"])
def test_completed_copy_and_export_discoverable_after_original_cleanup(tmp_path, mode):
    p, review, source, execution, draft = fixture(tmp_path, mode)
    runtime = p.run.runtime
    original = p.path.read_bytes(), source.read_bytes()
    execution.execute(draft, confirmed=True)
    anchor = execution.recovery_receipt.anchor_path
    report = inspect_interrupted_import(runtime, anchor, **STOPPED)
    copy, copy_receipt = restore_generated_import_backup(
        runtime, anchor, report["backup_restore_evidence_sha256"], **STOPPED)
    result, export_receipt = export_generated_library(p, "csv", **OPT)
    output = Path(result.file_path)
    execution.cleanup()
    assert not anchor.exists()
    fresh = RuntimeFixtureRun.create(runtime, **OPT)  # new app run, older output still visible
    before = files(copy.parent), files(output.parent), files(copy_receipt.parent)
    report = inventory.inventory_generated_outputs(fresh.runtime, **OPT)
    assert not report.unreadable_runs
    assert {r.path: r.folder for r in report.receipts} == {
        copy_receipt: copy.parent, export_receipt: output.parent}
    assert {r.path: r.status for r in report.folders} == {
        copy.parent: "receipt_candidate", output.parent: "receipt_candidate"}
    for kind, receipt, path in [
        ("backup_copy", copy_receipt, copy),
        ("spreadsheet_export", export_receipt, output),
    ]:
        verified = inventory.verify_inventory_receipt(fresh.runtime, kind, receipt, **OPT)
        assert verified.path == path and verified.receipt == receipt
        assert verified.size == path.stat().st_size
    assert (files(copy.parent), files(output.parent), files(copy_receipt.parent)) == before
    assert (p.path.read_bytes(), source.read_bytes()) == original
    review.cleanup()


def test_orphan_torn_duplicate_and_changed_output_are_not_confused(tmp_path, monkeypatch):
    p, review = setup(tmp_path, "portable")
    runtime = p.run.runtime
    result, receipt = export_generated_library(p, "csv", **OPT)
    output = Path(result.file_path)
    orphan = p.run.new_directory(RESTORE_PREFIX)
    untrusted = orphan / "restored-pre-import.sqlite3"
    untrusted.write_bytes(b"not a sqlite database; retain")
    logs = runtime.checked_path("logs")
    torn = logs / (RESTORE_PREFIX + uuid4().hex + ".json")
    torn.write_bytes(b'{"version":')
    duplicate = logs / (EXPORT_PREFIX + uuid4().hex + ".json")
    duplicate.write_bytes(receipt.read_bytes())
    before = files(orphan), files(output.parent), files(logs)
    # Metadata-only inventory must not call the output verifiers.
    original = inventory.verify_generated_export
    def must_not_verify(*args):
        raise AssertionError("Inventory must not bulk-verify output bytes.")
    monkeypatch.setattr(inventory, "verify_generated_export", must_not_verify)
    report = inventory.inventory_generated_outputs(runtime, **OPT)
    by_path = {f.path: f for f in report.folders}
    assert by_path[orphan].status == "no_linked_receipt"
    assert by_path[output.parent].status == "ambiguous_receipts"
    assert set(by_path[output.parent].receipt_candidates) == {receipt, duplicate}
    assert next(r for r in report.receipts if r.path == torn).folder is None
    with pytest.raises(ValueError, match="ambiguous"):
        inventory.verify_inventory_receipt(runtime, "spreadsheet_export", receipt, **OPT)
    with pytest.raises(ValueError, match="missing, unreadable"):
        inventory.verify_inventory_receipt(runtime, "backup_copy", torn, **OPT)
    assert (files(orphan), files(output.parent), files(logs)) == before
    # A same-folder metadata association still is not proof of intact output.
    monkeypatch.setattr(inventory, "verify_generated_export", original)
    duplicate.write_bytes(b"invalid duplicate")
    output.write_bytes(output.read_bytes() + b"changed")
    before = files(orphan), files(output.parent), files(logs)
    report = inventory.inventory_generated_outputs(runtime, **OPT)
    assert next(f for f in report.folders if f.path == output.parent).status == "receipt_candidate"
    with pytest.raises(ValueError, match="changed"):
        inventory.verify_inventory_receipt(runtime, "spreadsheet_export", receipt, **OPT)
    assert (files(orphan), files(output.parent), files(logs)) == before


def test_candidate_paths_do_not_authorize_cross_runtime_or_unknown_files(tmp_path):
    root, run = scope(tmp_path)
    unable = root.checked_path("work") / "gam-runtime-run-unfamiliar"
    unable.write_bytes(b"foreign")
    foreign = run.directory / "gam-import-restore-unfamiliar"
    foreign.write_bytes(b"not a directory")
    other = tmp_path / "other"
    other.mkdir()
    p, _ = setup(other, "standard")
    result, receipt = export_generated_library(p, "csv", **OPT)
    false_receipt = root.checked_path("logs") / receipt.name
    false_receipt.write_bytes(receipt.read_bytes())
    before = files(root.checked_path("logs")), files(run.directory), files(root.checked_path("work"))
    report = inventory.inventory_generated_outputs(root, **OPT)
    assert report.unreadable_runs == (unable,)
    assert next(f for f in report.folders if f.path == foreign).status == "unreadable_path"
    assert next(r for r in report.receipts if r.path == false_receipt).folder is None
    with pytest.raises(ValueError):
        inventory.verify_inventory_receipt(root, "spreadsheet_export", false_receipt, **OPT)
    with pytest.raises(ValueError):
        inventory.verify_inventory_receipt(root, "spreadsheet_export", receipt, **OPT)
    with pytest.raises(ValueError):
        inventory.verify_inventory_receipt(root, "backup_copy", false_receipt, **OPT)
    assert Path(result.file_path).exists()
    assert (files(root.checked_path("logs")), files(run.directory), files(root.checked_path("work"))) == before


@pytest.mark.parametrize("limit", ["entry", "run", "receipt", "folder"])
def test_inventory_limits_fail_closed_without_partial_or_deleted_evidence(tmp_path, monkeypatch, limit):
    runtime, run = scope(tmp_path)
    folder = run.new_directory(RESTORE_PREFIX)
    marker = folder / "pending"
    marker.write_bytes(b"retain")
    log = runtime.checked_path("logs") / (RESTORE_PREFIX + uuid4().hex + ".json")
    log.write_bytes(b"retain")
    attrs = {"entry": "_MAX_ENTRIES", "run": "_MAX_RUNS",
             "receipt": "_MAX_RECEIPTS", "folder": "_MAX_FOLDERS"}
    monkeypatch.setattr(inventory, attrs[limit], 0)
    with pytest.raises(inventory.InventoryLimitError):
        inventory.inventory_generated_outputs(runtime, **OPT)
    assert marker.read_bytes() == log.read_bytes() == b"retain"


def test_inventory_requires_explicit_generated_confirmation(tmp_path):
    runtime, run = scope(tmp_path)
    with pytest.raises(PermissionError):
        inventory.inventory_generated_outputs(runtime, development_mode=True)
    with pytest.raises(ValueError):
        inventory.inventory_generated_outputs(run, **OPT)
    assert not list(runtime.checked_path("logs").iterdir())


@pytest.mark.parametrize("mode", ["standard", "portable"])
def test_actual_recovery_dialog_can_verify_export_without_original_anchor(tmp_path, mode):
    code = r"""
from pathlib import Path
import sys
from unittest.mock import patch
from PySide6.QtWidgets import QApplication, QDialog
from game_archive_manager.app import MainWindow
from game_archive_manager.core.runtime_run import RuntimeFixtureRun
from game_archive_manager.library.generated_import_recovery_view import GeneratedImportRecoveryDialog
from game_archive_manager.library.generated_output_inventory_view import GeneratedOutputInventoryDialog
from game_archive_manager.library.generated_spreadsheet_export import export_generated_library
from test_generated_import_execution import setup
root = Path(sys.argv[1]); mode = sys.argv[2]
p, review = setup(root, mode)
result, receipt = export_generated_library(p, 'csv', development_mode=True, confirmed=True)
output = Path(result.file_path)
source_before, output_before, receipt_before = p.path.read_bytes(), output.read_bytes(), receipt.read_bytes()
orphan = p.run.new_directory('gam-import-restore-')
pending = orphan / 'pending'
pending.write_bytes(b'incomplete')
new_run = RuntimeFixtureRun.create(p.run.runtime, development_mode=True, confirmed=True)
app = QApplication([])
window = MainWindow(generated_library_runtime_run=new_run)
window.show()
panel = window.generated_library_view.connected_panel
assert panel.library_path is None
def exercise_inventory(dialog):
    assert "No linked receipt" in dialog.inventory_text.toPlainText()
    assert dialog.receipt.count() == 2
    assert not dialog.verify_button.isEnabled() and not dialog.verify()
    dialog.receipt.setCurrentIndex(1)
    assert dialog.verify_button.isEnabled()
    assert dialog.verify(), dialog.result.toPlainText()
    assert dialog.last_verified.path == output
    assert "Output not adopted" in dialog.result.toPlainText()
    assert dialog.refresh()
    assert dialog.last_verified is None and not dialog.verify_button.isEnabled()
    dialog.reject()
    return QDialog.DialogCode.Rejected
def exercise_recovery(dialog):
    assert dialog.receipt.count() == 1  # original import anchor not required
    with patch.object(GeneratedOutputInventoryDialog, 'exec', exercise_inventory):
        dialog.output_inventory_button.click()
    dialog.reject()
    return QDialog.DialogCode.Rejected
with patch.object(GeneratedImportRecoveryDialog, 'exec', exercise_recovery):
    assert panel.open_generated_import_recovery()
assert panel.library_path is None
assert p.path.read_bytes() == source_before and output.read_bytes() == output_before
assert receipt.read_bytes() == receipt_before and pending.read_bytes() == b'incomplete'
window.close()
print('OUTPUT_INVENTORY_GUI_OK', flush=True)
"""
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path), mode],
                          env=env, capture_output=True, text=True, timeout=100)
    assert proc.returncode == 0 and "OUTPUT_INVENTORY_GUI_OK" in proc.stdout, proc.stdout + proc.stderr
