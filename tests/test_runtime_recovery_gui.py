"""Actual generated Qt recovery panel using independently retained runtime receipts."""
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic

import pytest

DEV = {"development_mode": True}
CONFIRM = {"confirmed": True}


def env_for_qt():
    return dict(os.environ, QT_QPA_PLATFORM="offscreen",
                QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu")


@pytest.mark.parametrize("kind", ("extract", "download"))
@pytest.mark.parametrize("gated", (False, True))
def test_scoped_recovery_panel_exact_independent_receipt(kind, gated):
    env = env_for_qt()
    prefix = ("gam-scoped-native-extraction-" if kind == "extract" else "gam-download-hard-exit-tests-")
    with TemporaryDirectory(prefix=prefix) as tmp:
        root = Path(tmp).resolve(strict=True)
        tests = Path(__file__).resolve().parent
        if kind == "extract":
            seed = [str(tests / "test_runtime_native_extraction.py"), str(root), "gated_prepared" if gated else "prepared"]
        else:
            seed = [str(tests / "test_fixture_qt_download.py"), "--abrupt-download", str(root), "queue_gap", "2" if gated else "1"]
        child = subprocess.run([sys.executable, "-B", *seed], env=env, capture_output=True, text=True, timeout=100)
        assert child.returncode == 73, child.stdout + child.stderr
        other_temp = root / "other-process-temp"
        other_temp.mkdir()
        child_env = dict(env, TEMP=str(other_temp), TMP=str(other_temp), TMPDIR=str(other_temp))
        result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "recover", kind, str(root)],
                                env=child_env, capture_output=True, text=True, timeout=150)
        assert result.returncode == 0 and "PASS" in result.stdout, result.stdout + result.stderr


def _recover(kind, root):
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication
    from game_archive_manager.core.runtime_run import RuntimeFixtureRun
    from game_archive_manager.library.native_restart_recovery_panel import NativeRestartRecoveryPanel
    from game_archive_manager.library.native_restart_recovery import NativeRecoveryTicket, inspect_native_restart
    from game_archive_manager.library.native_download_recovery import NativeDownloadTicket, inspect_native_download

    receipt = (root / "runtime-receipt.json").read_text(encoding="utf-8")
    run = RuntimeFixtureRun.reopen(receipt, **DEV)
    workload_path = root / "workload-receipt.json"
    workload_receipt = workload_path.read_text(encoding="ascii") if workload_path.exists() else None
    gate = run.open_workload_gate(workload_receipt)
    original_name = "saved-ticket.json" if kind == "extract" else "saved-locator.json"
    locator_text = (root / original_name).read_text(encoding="utf-8")
    locator = json.loads(locator_text)
    manifest = json.loads(Path(locator["ticket"]).read_bytes())
    if kind == "extract":
        paths = [Path(manifest[k]["path"]) for k in ("decision", "gate", "journal", "reservation")]
        source = Path(manifest["directory"]) / "generated-fixture.zip"
        paths += [source, Path(locator["ticket"])]
    else:
        paths = [Path(manifest["journal"]), Path(manifest["queue"]["journal"]["path"]),
                 Path(manifest["queue"]["reservation"]["path"]), Path(locator["ticket"])]
        paths.append(Path(locator["ticket"]).parent / "generated-fixture.zip")
    before = tuple(p.read_bytes() for p in paths)
    foreign = RuntimeFixtureRun.create(run.runtime, **DEV, **CONFIRM).receipt()

    app = QApplication([])
    panel = NativeRestartRecoveryPanel(**DEV)
    panel.show()
    panel.locator.setPlainText(locator_text)

    def collect(success):
        deadline = monotonic() + 35
        while panel.busy and monotonic() < deadline:
            loop = QEventLoop()
            QTimer.singleShot(10, loop.quit)
            loop.exec()
        assert not panel.busy, panel.status.text()
        assert bool(panel.report.toPlainText()) == success, panel.status.text()
        assert not panel.runtime_receipt.isReadOnly()

    # An omitted scope may not recover a scoped ticket.
    assert panel.inspect()
    collect(False)
    for invalid in (" ", "x" * 8193, '{"version":1,"version":1}'):
        panel.runtime_receipt.setPlainText(invalid)
        assert not panel.inspect() and "receipt refused" in panel.status.text().lower()
        assert not panel.busy and not panel.report.toPlainText()
    panel.runtime_receipt.setPlainText(foreign)
    assert panel.inspect()
    collect(False)
    assert tuple(p.read_bytes() for p in paths) == before

    # Use separate clipboard fields. A programmatic edit then restoration
    # during a running child invalidates even textually identical results.
    QApplication.clipboard().setText(receipt)
    panel.paste_receipt_button.click()
    assert panel.runtime_receipt.toPlainText() == receipt and panel.locator.toPlainText() == locator_text
    if gate is not None:
        assert panel.inspect()
        collect(False)
        panel.workload_receipt.setPlainText(" ")
        assert not panel.inspect() and "workload receipt refused" in panel.status.text().lower()
        QApplication.clipboard().setText(workload_receipt.rstrip("\n"))
        panel.paste_workload_button.click()
        with gate.hold("download", **DEV, **CONFIRM):
            assert panel.inspect()
            collect(False)
        assert tuple(p.read_bytes() for p in paths) == before
        assert panel.inspect() and panel.workload_receipt.isReadOnly()
        panel.workload_receipt.setPlainText("")
        panel.workload_receipt.setPlainText(workload_receipt)
        collect(False)
        assert "changed during inspection" in panel.status.text()
    assert panel.inspect() and panel.runtime_receipt.isReadOnly()
    assert not panel.paste_receipt_button.isEnabled()
    panel.runtime_receipt.setPlainText(foreign)
    panel.runtime_receipt.setPlainText(receipt)
    collect(False)
    assert "changed during inspection" in panel.status.text()
    assert tuple(p.read_bytes() for p in paths) == before

    assert panel.inspect()
    collect(True)
    if gate is not None:
        panel.workload_receipt.setPlainText("")
        panel.workload_receipt.setPlainText(workload_receipt)
        assert not panel.report.toPlainText() and not panel.run_step() and not panel.acknowledge()
        assert panel.inspect()
        collect(True)
    if kind == "extract":
        assert panel.confirm_step.isEnabled() and not panel.step_button.isEnabled()
        panel.confirm_step.setChecked(True)
        assert panel.step_button.isEnabled()
    else:
        assert panel.stopped_writes.isEnabled() and not panel.acknowledge_button.isEnabled()
        panel.stopped_writes.setChecked(True)
        assert panel.acknowledge_button.isEnabled()
    # Changing only the receipt disarms the prior review and confirmation,
    # even when it is immediately restored before clicking an action.
    panel.runtime_receipt.setPlainText(foreign)
    panel.runtime_receipt.setPlainText(receipt)
    assert not panel.report.toPlainText() and not panel.run_step() and not panel.acknowledge()
    assert not panel.confirm_step.isChecked() and not panel.stopped_writes.isChecked()
    assert tuple(p.read_bytes() for p in paths) == before
    assert panel.inspect()
    collect(True)

    if kind == "extract":
        ticket = NativeRecoveryTicket(Path(locator["ticket"]), locator["sha256"])
        for action in ("reserve", "extract", "settle"):
            review = inspect_native_restart(ticket, runtime_run=run, resource_gate=gate, **DEV)
            assert review.next_step.action == action
            assert not panel.confirm_step.isChecked() and not panel.run_step()
            panel.confirm_step.setChecked(True)
            assert panel.run_step()
            assert not panel.inspect() and not panel.run_step() and not panel.close()
            assert panel.runtime_receipt.isReadOnly()
            assert panel.cancel_button.isEnabled() == (action == "extract")
            collect(True)
        final = inspect_native_restart(ticket, runtime_run=run, resource_gate=gate, **DEV)
        assert final.job.state == "finished" and final.inspection.status == "validated_complete"
        assert final.inspection.folder.is_relative_to(run.directory)
        assert (final.inspection.folder / "generated.iso").read_bytes() == b"generated demonstration bytes"
        assert all(p.read_bytes() == old for i, (p, old) in enumerate(zip(paths, before)) if i not in (2, 3))
    else:
        ticket = NativeDownloadTicket(Path(locator["ticket"]), locator["sha256"])
        prior = inspect_native_download(ticket, runtime_run=run, resource_gate=gate, **DEV)
        assert prior["queue_observation"]["status"] == "committed_awaiting_ack"
        panel.stopped_writes.setChecked(True)
        assert panel.acknowledge()
        assert not panel.acknowledge() and panel.runtime_receipt.isReadOnly()
        collect(True)
        final = inspect_native_download(ticket, runtime_run=run, resource_gate=gate, **DEV)
        assert final["queue_observation"]["status"] == "acknowledged"
        assert final["revision"] == prior["revision"] + 1
        assert all(p.read_bytes() == old for p, old in zip(paths[1:], before[1:]))
        assert paths[0].read_bytes() != before[0]
    assert panel.close()
    print("PASS", kind, flush=True)


def test_explicit_scoped_workspace_startup_and_controls():
    from game_archive_manager.core.runtime_run import RuntimeFixtureRun
    env = env_for_qt()
    with TemporaryDirectory(prefix="gam-scoped-workspace-") as tmp:
        root = Path(tmp).resolve(strict=True)
        selected = root / "selected runtime"
        command = [sys.executable, "-B", "-m", "game_archive_manager.library.generated_acquisition_workspace",
                   "--development-mode", "--smoke", "--runtime-root", str(selected),
                   "--runtime-mode", "portable", "--runtime-profile", "conservative"]
        refused = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)
        assert refused.returncode != 0 and not selected.exists()
        command.append("--confirm-runtime-run")

        def launch(args):
            result = subprocess.run(args, env=env, capture_output=True, text=True, timeout=45)
            assert result.returncode == 0 and "GENERATED_ACQUISITION_SMOKE_CLOSED" in result.stdout, result.stdout + result.stderr
            receipt = next(s.split("=", 1)[1] for s in result.stdout.splitlines()
                           if s.startswith("GENERATED_RUNTIME_RECEIPT="))
            run = RuntimeFixtureRun.reopen(receipt, **DEV)
            library = next(Path(s.split("=", 1)[1]) for s in result.stdout.splitlines()
                           if s.startswith("GENERATED_REVIEW_LIBRARY="))
            assert library.is_relative_to(run.directory) and library.exists()
            gate_receipt = next(s.split("=", 1)[1] for s in result.stdout.splitlines()
                                if s.startswith("GENERATED_WORKLOAD_RECEIPT=")) + "\n"
            from game_archive_manager.core.runtime_workload_gate import RuntimeWorkloadGate
            assert RuntimeWorkloadGate.open(run.runtime, gate_receipt, **DEV, confirmed=True).receipt() == gate_receipt
            return run, receipt, gate_receipt

        first, receipt, gate_receipt = launch(command)
        prior = tuple(first.directory.rglob("*.sqlite3"))
        before = tuple(p.read_bytes() for p in prior)
        refused = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)
        assert refused.returncode != 0 and tuple(p.read_bytes() for p in prior) == before
        existing = [*command, "--runtime-id", first.runtime.runtime_id]
        before_runs = tuple(sorted(first.runtime.checked_path("work").iterdir()))
        assert subprocess.run(existing, env=env, capture_output=True, text=True, timeout=30).returncode != 0
        assert subprocess.run([*existing, "--workload-receipt", gate_receipt + " "], env=env,
                              capture_output=True, text=True, timeout=30).returncode != 0
        assert tuple(sorted(first.runtime.checked_path("work").iterdir())) == before_runs
        second, _, repeated = launch([*existing, "--workload-receipt", gate_receipt])
        assert repeated == gate_receipt
        assert first.directory != second.directory and first.runtime.runtime_id == second.runtime.runtime_id
        assert tuple(p.read_bytes() for p in prior) == before
        result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), "controls", receipt],
                                env=env, capture_output=True, text=True, timeout=90)
        assert result.returncode == 0 and "PASS controls" in result.stdout, result.stdout + result.stderr
        assert tuple(p.read_bytes() for p in prior) == before


def _controls(receipt):
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from game_archive_manager.app import MainWindow
    from game_archive_manager.core.runtime_run import RuntimeFixtureRun

    origin = RuntimeFixtureRun.reopen(receipt, **DEV)
    run = RuntimeFixtureRun.create(origin.runtime, **DEV, **CONFIRM)
    app = QApplication([])
    with pytest.raises(ValueError, match="generated acquisition mode"):
        MainWindow(generated_runtime_run=run)
    window = MainWindow(generated_acquisition_mode=True, generated_runtime_run=run)
    workspace = window.acquisition_workspace
    panel, driver = workspace.review, workspace.driver
    window.show()
    workspace.tabs.setCurrentWidget(workspace.review_tab)

    row = lambda: driver.controller.capture().rows[0]
    driver.open_review(row())
    candidate = next(d.candidate.candidate_id for d in row().row.search.selection.decisions if d.status == "eligible")
    driver.prepare(row(), candidate)
    panel.refresh()
    panel.select_flag(row().row.flag.flag_id)
    assert not panel.visible_button.isEnabled() and not panel.runtime_receipt_saved.isChecked()
    with pytest.raises(PermissionError, match="runtime receipt"):
        panel.begin_native(row(), visible=True)
    assert panel.copy_runtime_receipt()
    assert QApplication.clipboard().text() == run.receipt()
    panel.runtime_receipt_saved.setChecked(True)
    assert panel.visible_button.isEnabled()
    panel.runtime_receipt_saved.setChecked(False)
    assert not panel.visible_button.isEnabled()
    panel.runtime_receipt_saved.setChecked(True)

    # Actual generated native bytes and independent copy controls; the embedded
    # review normally uses visible link input (already covered by legacy cases).
    panel.begin_native(row(), visible=False)
    session = driver.session_for(row())
    def wait(predicate):
        deadline = monotonic() + 20
        while monotonic() < deadline:
            app.processEvents()
            if predicate():
                return
            QTest.qWait(15)
        raise AssertionError(session.status)
    wait(lambda: session.status.phase == "active")
    driver.close_review(row())
    driver.release(row())
    wait(lambda: session.status.phase == "completed")
    driver.verify(row())
    driver.prepare_queue(row())
    driver.enqueue(row())
    panel.refresh()
    panel.select_flag(row().row.flag.flag_id)
    assert panel.copy_download_locator()
    download_locator = json.loads(QApplication.clipboard().text())
    assert set(download_locator) == {"ticket", "sha256"}
    panel.perform_extraction(panel.review_admission)
    panel.perform_extraction(panel.copy_recovery)
    recovery_locator = json.loads(QApplication.clipboard().text())
    assert set(recovery_locator) == {"ticket", "sha256"} and recovery_locator != download_locator
    panel.locator_saved.setChecked(True)
    assert panel.reserve_button.isEnabled()
    panel.runtime_receipt_saved.setChecked(False)
    assert not panel.reserve_button.isEnabled()
    with pytest.raises(PermissionError, match="runtime receipt"):
        panel.confirm_admission(row())
    assert not driver.generated.reservations.outstanding
    panel.runtime_receipt_saved.setChecked(True)
    assert panel.reserve_button.isEnabled()
    assert panel.copy_runtime_receipt() and QApplication.clipboard().text() == run.receipt()
    assert workspace.recovery.runtime_receipt.toPlainText() == ""
    assert window.close()
    print("PASS controls", flush=True)


if __name__ == "__main__":
    if sys.argv[1] == "recover":
        _recover(sys.argv[2], Path(sys.argv[3]))
    else:
        _controls(sys.argv[2])
