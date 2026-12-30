"""End-to-end interrupted automatic batch recovery using only generated Qt input."""
import json
import os
from pathlib import Path
import subprocess
import sys
from hashlib import sha256

import pytest

from game_archive_manager.core.runtime_root import RuntimeRoot, RuntimeConfig
from game_archive_manager.core.runtime_run import RuntimeFixtureRun
from game_archive_manager.core.runtime_workload_gate import RuntimeWorkloadGate
from game_archive_manager.library.generated_batch_recovery import (
    batch_owner, _require_stopped, discover_recoverable_batches, recover_batch_extraction,
)
from game_archive_manager.library.generated_library_placement import GeneratedLibraryPlacement
from game_archive_manager.library.generated_reviewed_library import reopen_reviewed_library
from game_archive_manager.library.digital import DigitalArchive

DEV = dict(development_mode=True, confirmed=True)


def test_interrupted_batch_recovered_after_owner_process_exit(tmp_path):
    child = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), str(tmp_path)],
        env=dict(os.environ, QT_QPA_PLATFORM="offscreen", QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu"),
        capture_output=True, text=True, timeout=100)
    assert child.returncode == 73, child.stdout + child.stderr
    old = RuntimeFixtureRun.reopen((tmp_path / "run.json").read_text(encoding="utf-8"), development_mode=True)
    gate = old.open_workload_gate((tmp_path / "gate.json").read_bytes().decode("ascii"))
    fresh = RuntimeFixtureRun.create(old.runtime, resource_gate=gate, **DEV)
    with pytest.raises(ValueError, match="still alive"):
        _require_stopped(batch_owner())
    pending = discover_recoverable_batches(fresh, gate)
    assert len(pending) == 1
    evidence = pending[0]
    assert not (evidence / "completed-1.json").exists()
    locator = evidence / "extraction-1.json"
    original_locator = locator.read_bytes()
    bad = json.loads(original_locator)
    bad["sha256"] = "0"*64
    locator.write_text(json.dumps(bad), encoding="utf-8")
    assert not discover_recoverable_batches(fresh, gate)
    locator.write_bytes(original_locator)
    with pytest.raises(PermissionError):
        recover_batch_extraction(evidence, fresh, gate)
    (tmp_path / "fresh.json").write_text(fresh.receipt(), encoding="utf-8")
    result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), str(tmp_path), "resume"],
        env=dict(os.environ, QT_QPA_PLATFORM="offscreen", QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu"),
        capture_output=True, text=True, timeout=140)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "STARTUP RECOVERY PASS" in result.stdout
    completion = json.loads((evidence / "completed-1.json").read_text(encoding="utf-8"))
    receipt = Path(completion["library_receipt"])
    assert completion["recovered"] and completion["source_retained"]
    assert completion["sha256"] == sha256(Path(completion["output"]).read_bytes()).hexdigest()
    placement = GeneratedLibraryPlacement(fresh, resource_gate=gate, **DEV)
    reopened = reopen_reviewed_library(receipt, placement, confirmed=True)
    record = DigitalArchive(reopened.require_library()).get_record(completion["version_id"])
    assert record["hash_matched"] == 1
    assert record["file_path"] == completion["output"]
    assert not discover_recoverable_batches(fresh, gate)
    assert (evidence / "batch-end.json").is_file()
    with pytest.raises(ValueError):
        recover_batch_extraction(evidence, fresh, gate, confirmed=True)


def _interrupt(root):
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QEventLoop, QTimer
    from time import monotonic
    from game_archive_manager.app import MainWindow
    from game_archive_manager.library.generated_batch_runner import eligible_batch_rows
    from game_archive_manager.library.persistent_job_journal import PersistentJobJournal
    app = QApplication([])
    runtime = RuntimeRoot.create(root / "runtime", RuntimeConfig("standard", "conservative"), **DEV)
    gate = RuntimeWorkloadGate.create(runtime, **DEV)
    run = RuntimeFixtureRun.create(runtime, resource_gate=gate, **DEV)
    (root / "run.json").write_text(run.receipt(), encoding="utf-8")
    (root / "gate.json").write_bytes(gate.receipt().encode("ascii"))
    window = MainWindow(generated_acquisition_mode=True, generated_runtime_run=run,
                        generated_acquisition_resource_gate=gate)
    window.show()
    app.processEvents()
    workspace = window.acquisition_workspace
    original_confirm = PersistentJobJournal.confirm
    def commit_then_terminate(self, plan, *args, **kwargs):
        result = original_confirm(self, plan, *args, **kwargs)
        if plan.event.action == "start" and plan.event.record.kind == "extract":
            # Simulate shutdown after durable extraction start, before a stop
            # or verified completion can be recorded. This child is disposable.
            os._exit(73)
        return result
    PersistentJobJournal.confirm = commit_then_terminate
    item, candidates = eligible_batch_rows(workspace.driver)[0]
    workspace.batch.start({item.row.flag.flag_id: candidates[0].candidate_id}, confirmed=True)
    deadline = monotonic() + 75
    while workspace.batch.active and monotonic() < deadline:
        wait = QEventLoop()
        QTimer.singleShot(20, wait.quit)
        wait.exec()
    raise AssertionError(f"Expected child interruption; {workspace.batch.status}")


def _resume(root):
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QEventLoop, QTimer
    from time import monotonic
    from game_archive_manager.app import MainWindow
    app = QApplication([])
    run = RuntimeFixtureRun.reopen((root / "fresh.json").read_text(encoding="utf-8"), development_mode=True)
    gate = run.open_workload_gate((root / "gate.json").read_bytes().decode("ascii"))
    window = MainWindow(generated_acquisition_mode=True, generated_runtime_run=run,
                        generated_acquisition_resource_gate=gate)
    window.show()
    workspace = window.acquisition_workspace
    deadline = monotonic() + 110
    while "Recovered Library" not in [workspace.tabs.tabText(i) for i in range(workspace.tabs.count())]:
        if monotonic() > deadline or workspace.batch_status.text().startswith("Recovery needs attention"):
            raise AssertionError(workspace.batch_status.text())
        loop = QEventLoop()
        QTimer.singleShot(20, loop.quit)
        loop.exec()
    assert not workspace._automatic_recovery
    assert "Recovered 1 interrupted extraction" in workspace.batch_status.text()
    assert workspace.tabs.currentWidget() is workspace.library_tab
    assert window.close()
    print("STARTUP RECOVERY PASS", flush=True)


if __name__ == "__main__":
    (_resume if len(sys.argv) > 2 else _interrupt)(Path(sys.argv[1]))
