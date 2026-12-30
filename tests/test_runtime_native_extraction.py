"""Actual native generated download, scoped extraction and fresh-process recovery."""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory, gettempdir
from time import monotonic

import pytest

from game_archive_manager.core.runtime_run import RuntimeFixtureRun
from game_archive_manager.library.cooperative_worker_gate import CooperativeWorkerGate
from game_archive_manager.library.native_restart_recovery import (
    NativeRecoveryTicket, _open_ticket, inspect_native_restart,
)

DEV = {"development_mode": True}
CONFIRM = {"confirmed": True}


@pytest.mark.parametrize("boundary", ("prepared", "completed", "scope_changed", "gated_completed", "gated_prepared"))
def test_runtime_native_extraction_restart(boundary):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu")
    with TemporaryDirectory(prefix="gam-scoped-native-extraction-") as tmp:
        root = Path(tmp).resolve(strict=True)
        child = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), str(root), boundary],
                               env=env, capture_output=True, text=True, timeout=100)
        assert child.returncode == 73, child.stdout + child.stderr
        raw_receipt = (root / "runtime-receipt.json").read_text(encoding="utf-8")
        run = RuntimeFixtureRun.reopen(raw_receipt, **DEV)
        workload_receipt = (root / "workload-receipt.json").read_text(encoding="ascii") if boundary.startswith("gated") else None
        workload = run.open_workload_gate(workload_receipt)
        locator = json.loads((root / "saved-ticket.json").read_text(encoding="utf-8"))
        ticket = NativeRecoveryTicket(Path(locator["ticket"]), locator["sha256"])
        manifest = json.loads(ticket.path.read_bytes())
        assert manifest["version"] == 3 and manifest["runtime_scope_sha256"] == run.digest()
        files = tuple(Path(manifest[k]["path"]) for k in ("decision", "gate", "journal", "reservation"))
        decision, gate, jobs, ledger = files
        download = Path(manifest["directory"]) / "generated-fixture.zip"
        assert all(p.is_relative_to(run.directory) for p in (*files, download, ticket.path))
        protected = (decision, gate, download, ticket.path)
        original = tuple((p.stat().st_ino, p.read_bytes()) for p in protected)
        stores = lambda: (jobs.read_bytes(), ledger.read_bytes())
        before = stores()
        # Still within the original temp area: v3 must not be accepted as a
        # legacy locator just because it happens to be stored there.
        with pytest.raises(ValueError):
            inspect_native_restart(ticket, **DEV)
        foreign = RuntimeFixtureRun.create(run.runtime, **DEV, **CONFIRM)
        with pytest.raises(ValueError):
            inspect_native_restart(ticket, runtime_run=foreign, **DEV)
        with _open_ticket(ticket, run) as frame:
            # Opening as a legacy store, even with an omitted scope descriptor,
            # must not bypass the original persistent gate identity.
            scoped = frame.gate
            with pytest.raises(ValueError, match="runtime receipt"):
                CooperativeWorkerGate.open(scoped.store, scoped._journal, scoped._reservations, **DEV)
            with pytest.raises(ValueError, match="identity"):
                CooperativeWorkerGate.open(replace(scoped.store, runtime_scope_sha256=None),
                                           scoped._journal, scoped._reservations, **DEV)
        assert stores() == before

        # The next process has a different host temporary directory. All
        # locator and extraction paths must still stay in the selected run.
        unexpected_temp = root / "different-host-temp"
        unexpected_temp.mkdir()
        env = dict(env, TEMP=str(unexpected_temp), TMP=str(unexpected_temp), TMPDIR=str(unexpected_temp))
        command = [sys.executable, "-B", "-m", "game_archive_manager.library.native_restart_recovery",
                   "--development-mode", "--ticket", str(ticket.path), "--sha256", ticket.sha256,
                   "--runtime-receipt", raw_receipt]

        if workload is not None:
            with pytest.raises(ValueError):
                inspect_native_restart(ticket, runtime_run=run, **DEV)
            refused = subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)
            assert refused.returncode != 0 and stores() == before
            command += ["--workload-receipt", workload_receipt]
            with workload.hold("download", **DEV, **CONFIRM):
                refused = subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)
                assert refused.returncode != 0 and stores() == before

        def call(*args, ok=True):
            result = subprocess.run([*command, *args], env=env, capture_output=True, text=True, timeout=60)
            if ok:
                assert result.returncode == 0, result.stdout + result.stderr
                return json.loads(result.stdout)
            assert result.returncode != 0, result.stdout + result.stderr

        def step(report, expected):
            review = report["next_step"]
            assert review["action"] == expected
            args = ["--confirm-recovery", expected, "--review-sha256", review["review_sha256"]]
            if expected in ("reserve", "retry"):
                args.append("--authorize-fixture-capacity")
            unchanged = stores()
            call(*args, ok=False)
            assert stores() == unchanged
            return call(*args, "--writes-stopped")

        report = call()
        assert stores() == before
        if boundary in ("prepared", "gated_prepared"):
            assert report["job"]["state"] == "queued"
            report = step(report, "reserve")
            assert report["job"]["state"] == "reserved"
            report = step(report, "extract")
        elif boundary == "scope_changed":
            assert report["job"]["state"] == "started"
            assert report["inspection"]["status"] == "review_required"
            assert not list(ledger.parent.glob("gam-extraction-fixture-*"))
            interrupted_attempt = report["job"]["attempt_id"]
            report = step(report, "interrupt")
            assert report["job"]["state"] == "finished" and report["job"]["outcome"] == "interrupted"
            report = step(report, "retry")
            assert report["job"]["state"] == "reserved"
            report = step(report, "extract")
            assert report["job"]["attempt_id"] != interrupted_attempt
        else:
            assert report["job"]["state"] == "stopped"
        assert report["job"]["outcome"] == "completed"
        assert report["inspection"]["status"] == "validated_complete"
        folders = list(ledger.parent.glob("gam-extraction-fixture-*"))
        assert len(folders) == 1 and folders[0].is_relative_to(run.directory)
        member = folders[0] / "generated.iso"
        assert member.read_bytes() == b"generated demonstration bytes"
        member_identity = member.stat().st_ino
        final = step(report, "settle")
        assert final["job"]["state"] == "finished" and final["job"]["outcome"] == "completed"
        assert final["inspection"]["status"] == "validated_complete"
        assert final["next_step"] is None
        assert call() == final
        assert member.stat().st_ino == member_identity
        assert tuple((p.stat().st_ino, p.read_bytes()) for p in protected) == original


def _seed(root, boundary):
    from unittest.mock import patch
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from game_archive_manager.core.runtime_root import RuntimeConfig, RuntimeRoot
    from game_archive_manager.library import fixture_qt_download, manual_decision_demo, decision_journal
    from game_archive_manager.library.fixture_qt_managed_review_demo import NativeManagedReviewDemo

    root = Path(root).resolve(strict=True)
    assert root.parent == Path(gettempdir()).resolve(strict=True)
    assert root.name.startswith("gam-scoped-native-extraction-") and not any(root.iterdir())
    assert boundary in ("prepared", "completed", "scope_changed", "gated_completed", "gated_prepared")
    runtime = RuntimeRoot.create(root / "GAM Runtime", RuntimeConfig("portable", "conservative"), **DEV, **CONFIRM)
    from game_archive_manager.core.runtime_workload_gate import RuntimeWorkloadGate, WorkloadBusyError
    gate = RuntimeWorkloadGate.create(runtime, **DEV, **CONFIRM) if boundary.startswith("gated") else None
    run = RuntimeFixtureRun.create(runtime, resource_gate=gate, **DEV, **CONFIRM)
    (root / "runtime-receipt.json").write_text(run.receipt(), encoding="utf-8")
    if gate is not None:
        (root / "workload-receipt.json").write_text(gate.receipt(), encoding="ascii")

    def fallback(**kwargs):
        raise AssertionError("Unexpected host temporary fixture allocation")

    app = QApplication([])
    def wait(predicate):
        end = monotonic() + 20
        while monotonic() < end:
            app.processEvents()
            if predicate():
                return
            QTest.qWait(15)
        raise AssertionError("Native generated download boundary was not reached.")

    with patch.object(fixture_qt_download, "mkdtemp", fallback), \
         patch.object(manual_decision_demo, "mkdtemp", fallback), \
         patch.object(decision_journal, "mkdtemp", fallback):
        driver = NativeManagedReviewDemo(runtime_run=run, resource_gate=gate, **DEV)
        row = lambda: driver.controller.capture().rows[0]
        driver.open_review(row())
        candidate = next(d.candidate.candidate_id for d in row().row.search.selection.decisions if d.status == "eligible")
        driver.prepare(row(), candidate)
        driver.start(row(), unknown_total=True)
        session = driver.session_for(row())
        wait(lambda: session.status.phase == "active")
        driver.close_review(row())
        driver.release(row())
        wait(lambda: session.status.phase == "completed")
        driver.verify(row())
        driver.prepare_queue(row())
        driver.enqueue(row())
        handoff = driver.extraction_handoff(row())
        coordinator = driver._extraction
        assert coordinator._gate is None and not driver.generated.reservations.outstanding
        review = coordinator.preview_admission(handoff)
        ticket = coordinator.prepare_admission_recovery(review, **CONFIRM)
        with (root / "saved-ticket.json").open("x", encoding="utf-8") as stream:
            json.dump({"ticket": str(ticket.path), "sha256": ticket.sha256}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        assert ticket.path.is_relative_to(run.directory)
        if boundary not in ("prepared", "gated_prepared"):
            result = coordinator.confirm_admission(review, recovery_ticket=ticket, locator_saved=True,
                                                   capacity_authorized=True, **CONFIRM)
            assert result.decision.admitted
            preview = coordinator.preview_extraction(handoff)
            if boundary in ("completed", "gated_completed"):
                if gate is None:
                    result = coordinator.confirm_extraction(handoff, preview, **CONFIRM)
                else:
                    before = driver.generated.queue.history(), driver.generated.reservations.history()
                    with gate.hold("download", **DEV, **CONFIRM):
                        with pytest.raises(WorkloadBusyError):
                            driver.start_extraction(row(), preview, **CONFIRM)
                    assert not coordinator.busy and (driver.generated.queue.history(), driver.generated.reservations.history()) == before
                    driver.start_extraction(row(), preview, **CONFIRM)
                    # QTest.qWait can retain the GIL while the Python worker
                    # is doing checked filesystem I/O. Pump GUI events but
                    # use a bounded join to yield Python execution fairly.
                    thread = driver._extraction_controller._thread
                    deadline = monotonic() + 20
                    while thread.is_alive() and monotonic() < deadline:
                        app.processEvents()
                        thread.join(timeout=0.015)
                    assert not thread.is_alive(), "Generated extraction worker did not terminate."
                    assert driver.extraction_active  # still charged until collected
                    with pytest.raises(WorkloadBusyError):
                        with gate.hold("download", **DEV, **CONFIRM):
                            pytest.fail("Uncollected extraction must retain admission.")
                    completion = driver._extraction_controller.poll()
                    assert completion.error is None
                    result = completion.result
                    with gate.hold("download", **DEV, **CONFIRM):
                        assert not driver.extraction_active
                assert result.outcome == "completed" and result.folder.is_relative_to(run.directory)
                assert coordinator.inspect(handoff).status == "validated_complete"
            else:
                # Substitute an otherwise unused role after durable start,
                # before any output allocation. The scope check must refuse
                # the worker and any stopped-write journal commit until the
                # original directory is explicitly restored for review.
                logs = runtime.checked_path("logs")
                retained = logs.with_name("retained-original-logs")
                changed = []
                def swap_role(progress):
                    assert not changed
                    logs.rename(retained)
                    logs.mkdir()
                    changed.append(True)
                try:
                    with pytest.raises((ValueError, OSError)):
                        coordinator.confirm_extraction(handoff, preview, on_progress=swap_role, **CONFIRM)
                finally:
                    if changed:
                        logs.rmdir()
                        retained.rename(logs)
                assert changed and coordinator.can_inspect_uncertain(handoff)
                assert coordinator.inspect_uncertain(handoff).job.state == "started"
        os._exit(73)


if __name__ == "__main__":
    _seed(sys.argv[1], sys.argv[2])
