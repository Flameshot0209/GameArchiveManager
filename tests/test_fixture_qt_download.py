"""Actual native QtWebEngine requests against single-use generated loopback bytes.

Each native scenario runs in its own process so Qt/Chromium lifetime is bounded
and failures are reported rather than hidden by a native crash in the main suite.
No Windows acceptance or external sources are simulated or claimed.
"""
from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory, mkdtemp, gettempdir
from time import monotonic
from unittest.mock import patch

import pytest

_CASES = ("explicit_defer", "complete_queue", "independent_profiles", "unrelated_progress_during_native_receipt", "unknown_total",
          "foreign_page", "stale_review", "close_awaiting", "changed_artifact", "cancel", "tampered_file",
          "lost_start_receipt", "lost_callback_receipt", "existing_target",
          "interactive_panel", "tamper_before_enqueue", "pause_resume", "pause_cancel",
          "pause_unknown", "pause_two_requests", "download_restart_cancelled", "download_restart_seal_refused")


@pytest.mark.parametrize("scenario", _CASES)
def test_native_generated_request(scenario):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen",
               QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu")
    result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), scenario],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    assert f"PASS {scenario}" in result.stdout


@pytest.mark.parametrize("boundary", ("active", "prepared", "queue_gap", "queued"))
@pytest.mark.parametrize("runtime_scoped", (False, True), ids=("legacy", "runtime"))
def test_native_download_abrupt_restart(boundary, runtime_scoped):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen",
               QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu")
    with TemporaryDirectory(prefix="gam-download-hard-exit-tests-") as tmp:
        root = Path(tmp).resolve(strict=True)
        log = root / "child.log"
        with log.open("w", encoding="utf-8") as stream:
            run = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()),
                                  "--abrupt-download", str(root), boundary, str(int(runtime_scoped))],
                                 env=env, stdout=stream, stderr=subprocess.STDOUT, timeout=60)
        assert run.returncode == 73, log.read_text(encoding="utf-8", errors="replace")
        locator = json.loads((root / "saved-locator.json").read_text(encoding="utf-8"))
        ticket = Path(locator["ticket"])
        manifest = json.loads(ticket.read_text(encoding="utf-8"))
        journal = Path(manifest["journal"])
        assert ticket.is_relative_to(root) and journal.is_relative_to(root)
        jobs = Path(manifest["queue"]["journal"]["path"])
        ledger = Path(manifest["queue"]["reservation"]["path"])
        assert jobs.is_relative_to(root) and ledger.is_relative_to(root)
        paths = (ticket, journal, jobs, ledger)
        before = tuple(p.read_bytes() for p in paths)
        command = [sys.executable, "-B", "-m", "game_archive_manager.library.native_download_recovery",
                   "--development-mode", "--ticket", str(ticket), "--sha256", locator["sha256"]]
        if runtime_scoped:
            from game_archive_manager.core.runtime_run import RuntimeFixtureRun
            receipt = (root / "runtime-receipt.json").read_text(encoding="utf-8")
            scope = RuntimeFixtureRun.reopen(receipt, development_mode=True)
            assert manifest["version"] == 3 and manifest["runtime_scope_sha256"] == scope.digest()
            assert all(path.is_relative_to(scope.directory) for path in paths)
            missing = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)
            assert missing.returncode != 0
            foreign = RuntimeFixtureRun.create(scope.runtime, development_mode=True, confirmed=True)
            wrong = subprocess.run([*command, "--runtime-receipt", foreign.receipt()],
                                   env=env, capture_output=True, text=True, timeout=30)
            assert wrong.returncode != 0
            assert tuple(p.read_bytes() for p in paths) == before
            # The independent explicit scope must not depend on the restarting
            # process's host temporary directory being the original one.
            changed_temp = root / "unrelated-process-temp"
            changed_temp.mkdir()
            env = dict(env, TEMP=str(changed_temp), TMP=str(changed_temp), TMPDIR=str(changed_temp))
            command += ["--runtime-receipt", receipt]
        else:
            assert manifest["version"] == 2
        observed = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)
        assert observed.returncode == 0, observed.stdout + observed.stderr
        result = json.loads(observed.stdout)
        if boundary == "active":
            assert result["status"] == "transferring" and result["last_action"] in (None, "progress")
            assert result["file_observation"] == "not_inspected"
            assert result["queue_observation"] == {"status": "not_prepared"}
        else:
            assert result["status"] == ("extraction_queued" if boundary == "queued" else "extraction_queue_prepared")
            assert result["last_action"] == "complete" and result["file_observation"] == "matches_plan"
            q = result["queue_observation"]
            assert q["status"] == {"prepared": "not_inserted", "queue_gap": "committed_awaiting_ack",
                                   "queued": "acknowledged"}[boundary]
            assert q["queue_revision"] == (0 if boundary == "prepared" else 1)
            assert q["reservation_revision"] == 0 and q["job_state"] == (None if boundary == "prepared" else "queued")
            review = q["acknowledgement_review_sha256"]
            assert (review is not None) == (boundary == "queue_gap")
            # An acknowledgement must never manufacture a missing job or re-ack a completed receipt.
            bad = subprocess.run([*command, "--acknowledge-queue", "--review-sha256", "0"*64, "--writes-stopped"],
                                 env=env, capture_output=True, text=True, timeout=30)
            assert bad.returncode != 0
            assert tuple(p.read_bytes() for p in paths) == before
            if boundary == "queue_gap":
                missing_attestation = subprocess.run([*command, "--acknowledge-queue", "--review-sha256", review],
                                                      env=env, capture_output=True, text=True, timeout=30)
                assert missing_attestation.returncode != 0
                output = ticket.parent / "generated-fixture.zip"
                original = output.read_bytes()
                output.write_bytes(b"X" * len(original))
                changed = subprocess.run([*command, "--acknowledge-queue", "--review-sha256", review, "--writes-stopped"],
                                         env=env, capture_output=True, text=True, timeout=30)
                assert changed.returncode != 0
                output.write_bytes(original)
                # Missing exact queue file does not erase the historical download decision.
                elsewhere = jobs.with_name("jobs-retained.sqlite3")
                jobs.rename(elsewhere)
                missing = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)
                assert missing.returncode == 0 and json.loads(missing.stdout)["queue_observation"] == {"status": "review_required"}
                elsewhere.rename(jobs)
                assert tuple(p.read_bytes() for p in paths) == before
                ack_command = ([*command, "--acknowledge-queue", "--review-sha256", review, "--writes-stopped"]
                               if runtime_scoped else
                               [sys.executable, "-B", str(Path(__file__).resolve()), "--ack-abrupt-queue", str(root)])
                ack = subprocess.run(ack_command, env=env, capture_output=True, text=True, timeout=60)
                assert ack.returncode == 0, ack.stdout + ack.stderr
                assert journal.read_bytes() != before[1]
                assert (ticket.read_bytes(), jobs.read_bytes(), ledger.read_bytes()) == (before[0], before[2], before[3])
                after = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)
                assert after.returncode == 0
                final = json.loads(after.stdout)
                assert final["status"] == "extraction_queued" and final["revision"] == result["revision"] + 1
                assert final["queue_observation"] == {**q, "status": "acknowledged", "acknowledgement_review_sha256": None}
                before = tuple(p.read_bytes() for p in paths)
        assert tuple(p.read_bytes() for p in paths) == before
        # Copying the correct digest to another named fixture directory is not adoption.
        relocated = Path(mkdtemp(prefix="gam-native-browser-fixture-",
                                 dir=scope.directory if runtime_scoped else root)) / ticket.name
        relocated.write_bytes(before[0])
        command[command.index(str(ticket))] = str(relocated)
        refused = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)
        assert refused.returncode != 0 and "inspection refused" in refused.stderr


def _abrupt_download(root, boundary, runtime_scoped=False, gated=False):
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from game_archive_manager.library import fixture_qt_download, manual_decision_demo, decision_journal
    from game_archive_manager.library.fixture_qt_managed_review_demo import NativeManagedReviewDemo

    root = Path(root).resolve(strict=True)
    assert root.parent == Path(gettempdir()).resolve(strict=True) and root.name.startswith("gam-download-hard-exit-tests-")
    assert boundary in ("active", "prepared", "queue_gap", "queued")
    dev = {"development_mode": True}
    app = QApplication([])
    runtime_args = {}
    if runtime_scoped:
        from game_archive_manager.core.runtime_root import RuntimeConfig, RuntimeRoot
        from game_archive_manager.core.runtime_run import RuntimeFixtureRun
        runtime = RuntimeRoot.create(root / "GAM Runtime", RuntimeConfig("portable", "conservative"),
                                     confirmed=True, **dev)
        from game_archive_manager.core.runtime_workload_gate import RuntimeWorkloadGate
        gate = RuntimeWorkloadGate.create(runtime, confirmed=True, **dev) if gated else None
        run = RuntimeFixtureRun.create(runtime, confirmed=True, resource_gate=gate, **dev)
        (root / "runtime-receipt.json").write_text(run.receipt(), encoding="utf-8")
        if gated:
            (root / "workload-receipt.json").write_text(gate.receipt(), encoding="ascii")
        runtime_args = {"runtime_run": run, "resource_gate": gate}
    def directory(*, prefix):
        assert not runtime_scoped, "Unexpected host temporary fixture allocation"
        return mkdtemp(prefix=prefix, dir=root)
    def wait(predicate):
        end = monotonic() + 15
        while monotonic() < end:
            app.processEvents()
            if predicate():
                return
            QTest.qWait(15)
        raise AssertionError("Abrupt native download boundary was not reached.")
    with patch.object(fixture_qt_download, "mkdtemp", directory), \
         patch.object(manual_decision_demo, "mkdtemp", directory), \
         patch.object(decision_journal, "mkdtemp", directory):
        driver = NativeManagedReviewDemo(**dev, **runtime_args)
        row = lambda: driver.controller.capture().rows[0]
        driver.open_review(row())
        candidate = next(d.candidate.candidate_id for d in row().row.search.selection.decisions if d.status == "eligible")
        driver.prepare(row(), candidate)
        driver.start(row(), unknown_total=True)
        session = driver.session_for(row())
        wait(lambda: session.status.phase == "active")
        ticket = session._download_ticket
        assert ticket.path.is_relative_to(root)
        if boundary != "active":
            driver.close_review(row())
            driver.release(row())
            wait(lambda: session.status.phase == "completed")
            driver.verify(row())
            driver.prepare_queue(row())
            if boundary == "queued":
                driver.enqueue(row())
                assert row().row.flag.status == "extraction_queued"
                if runtime_scoped:
                    handoff = driver.extraction_handoff(row())
                    assert handoff._runtime_run is run
                    assert handoff.read()[1] == driver.generated.payload
                    assert driver._extraction._gate is None
                    assert not driver.generated.reservations.outstanding
            elif boundary == "queue_gap":
                # Real queue commit, then process self-exit before the decision
                # acknowledgement append. No exception simulation or cleanup.
                def exit_before_ack(self, db, state, flag_id, action, payload):
                    assert action == "ack_queue" and len(driver.generated.queue.history()) == 1
                    with (root / "saved-locator.json").open("x", encoding="utf-8") as stream:
                        json.dump({"ticket": str(ticket.path), "sha256": ticket.sha256}, stream)
                        stream.flush()
                        os.fsync(stream.fileno())
                    os._exit(73)
                with patch.object(decision_journal.DecisionJournal, "_append", exit_before_ack):
                    driver.enqueue(row())
                raise AssertionError("Expected actual self-exit before acknowledgement")
        # Separate save and real process exit; do not run disposal or journal cleanup.
        with (root / "saved-locator.json").open("x", encoding="utf-8") as stream:
            json.dump({"ticket": str(ticket.path), "sha256": ticket.sha256}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os._exit(73)


def _ack_abrupt_queue(root):
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from game_archive_manager.library.native_restart_recovery_panel import NativeRestartRecoveryPanel

    root = Path(root).resolve(strict=True)
    assert root.parent == Path(gettempdir()).resolve(strict=True) and root.name.startswith("gam-download-hard-exit-tests-")
    app = QApplication([])
    panel = NativeRestartRecoveryPanel(development_mode=True)
    panel.show()
    panel.locator.setPlainText((root / "saved-locator.json").read_text(encoding="utf-8"))
    def wait():
        end = monotonic() + 25
        while panel.busy and monotonic() < end:
            app.processEvents()
            QTest.qWait(15)
        assert not panel.busy, panel.status.text()
    panel.inspect_button.click()
    wait()
    assert "committed_awaiting_ack" in panel.report.toPlainText(), panel.status.text()
    assert panel.stopped_writes.isEnabled() and not panel.acknowledge_button.isEnabled()
    assert not panel.acknowledge() and not panel.step_button.isEnabled()
    panel.stopped_writes.setChecked(True)
    assert panel.acknowledge_button.isEnabled()
    panel.acknowledge_button.click()
    wait()
    assert "Existing queue event acknowledged" in panel.status.text(), panel.status.text()
    assert "Queue receipt: acknowledged" in panel.report.toPlainText()
    assert not panel.acknowledge_button.isEnabled() and not panel.step_button.isEnabled()
    assert not panel.acknowledge() and not panel.run_step()
    panel.close()
    app.processEvents()


def _run(name):
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QApplication
    from PySide6.QtWebEngineCore import QWebEnginePage
    from game_archive_manager.library import fixture_qt_download as module, manual_decision_demo, decision_journal
    from game_archive_manager.library.fixture_qt_managed_review_demo import NativeManagedReviewDemo, NativeManagedReviewPanel
    from game_archive_manager.library.decision_journal import DecisionJournal
    from game_archive_manager.library.fixture_qt_download import FixtureQtDownload
    from game_archive_manager.library.manual_decision_review import ManualDecisionReview
    from game_archive_manager.library.native_download_recovery import inspect_native_download
    from game_archive_manager.library.native_restart_recovery_panel import NativeRestartRecoveryPanel
    from game_archive_manager.library.persistent_job_journal import PersistentJobJournal
    from game_archive_manager.library.queue_dashboard import capture_queue_dashboard
    from test_fixture_managed_review import FixtureManagedReviewTests, DEV, CONFIRM

    app = QApplication([])
    case = FixtureManagedReviewTests(methodName="test_synthetic_only_and_capture_is_read_only")
    case.setUp()
    sessions = []

    def wait(predicate, timeout=10):
        limit = monotonic() + timeout
        while monotonic() < limit:
            app.processEvents()
            if predicate():
                return
            QTest.qWait(15)
        raise AssertionError(f"Native fixture timed out: {[s.status for s in sessions]}")

    def create(index=0, **kwargs):
        page, request, inputs = case.prepare(index)
        session = FixtureQtDownload(case.review, page, request, **inputs, **DEV, **kwargs)
        sessions.append(session)
        return session

    def active(session):
        session.start(**CONFIRM)
        wait(lambda: session.status.phase != "awaiting_request")
        assert session.status.phase == "active", session.status

    def complete(session):
        session.release_response(**CONFIRM)
        wait(lambda: session.status.phase != "active")
        assert session.status.phase == "completed", session.status

    def close_all():
        for session in sessions:
            if session.status.phase == "active":
                session.cancel(**CONFIRM)
            elif session.status.phase == "awaiting_request":
                session.close_review(**CONFIRM)
            wait(lambda: session._native is None or session._native.isFinished())
            session.dispose(**CONFIRM)
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()

    try:
        # Even deliberately retained failure evidence is inside a test-only root.
        with TemporaryDirectory(prefix="gam-native-qt-tests-") as root, \
             patch.object(module, "mkdtemp", lambda *, prefix: mkdtemp(prefix=prefix, dir=root)):
            try:
                if name == "explicit_defer":
                    page, request, inputs = case.prepare()
                    with pytest.raises(PermissionError):
                        FixtureQtDownload(case.review, page, request, **inputs)
                    with pytest.raises(ValueError):
                        FixtureQtDownload(case.review, page, replace(request), **inputs, **DEV)
                    session = FixtureQtDownload(case.review, page, request, **inputs, **DEV)
                    sessions.append(session)
                    assert session._profile.isOffTheRecord() and not session._response.served
                    with pytest.raises(PermissionError):
                        session.start()
                    session.close_review(**CONFIRM)
                    assert session.status.phase == "deferred" and not session._response.served
                    assert case.row().row.flag.status == "deferred" and case.row().row.flag.transfer is None
                    with pytest.raises(ValueError):
                        session.start(**CONFIRM)

                elif name == "complete_queue":
                    session = create(hold_response=True)
                    active(session)
                    assert session._native.page() is session._page
                    assert session._native.id() == session.status.native_request_id
                    with pytest.raises(ValueError):
                        session.start(**CONFIRM)
                    session.close_review(**CONFIRM)
                    assert not case.row().row.flag.session_open and case.row().kind == "started"
                    complete(session)
                    assert session._output.read_bytes() == case.payload
                    assert case.row().row.flag.status == "verification_pending"
                    journal = PersistentJobJournal.create(case.store, **DEV)
                    try:
                        with pytest.raises(ValueError):
                            case.review.prepare_queue(case.row(), journal, **CONFIRM)
                        session.verify(**CONFIRM)
                        assert case.row().row.flag.status == "extraction_intent_ready"
                        case.review.prepare_queue(case.row(), journal, **CONFIRM)
                        assert not journal.history()
                        case.review.reconcile_queue(case.row(), journal, **CONFIRM)
                        case.review.reconcile_queue(case.row(), journal, **CONFIRM)
                        assert len(journal.history()) == 1
                        assert len(capture_queue_dashboard(journal, **DEV).rows(kind="extract")) == 1
                        assert not case.store.outstanding
                    finally:
                        journal.close()

                elif name == "independent_profiles":
                    first = create(hold_response=True)
                    active(first)
                    wait(lambda:first.status.reported_total_bytes == len(case.payload))
                    first.close_review(**CONFIRM)
                    second = create(1, hold_response=True)
                    active(second)
                    assert first._profile is not second._profile and first._page is not second._page
                    assert first._response.url != second._response.url and first._directory != second._directory
                    assert first._native is not second._native and case.row().kind == case.row(1).kind == "started"
                    second.cancel(**CONFIRM)
                    wait(lambda:second.status.phase != "active")
                    assert second.status.phase == "cancelled", second.status
                    assert case.row(1).row.flag.status == "cancelled" and case.row().kind == "started"
                    complete(first)
                    first.verify(**CONFIRM)
                    assert case.row().row.flag.status == "extraction_intent_ready"
                    assert case.row(1).row.flag.status == "cancelled"

                elif name == "unrelated_progress_during_native_receipt":
                    # A genuine registered stream revision advances after
                    # explicit native start, before the Qt request callback.
                    from game_archive_manager.library.fixture_browser_bridge import FixtureBrowserCallback
                    other_page, other_request = case.start(0)
                    session = create(1, hold_response=True)
                    advanced = []
                    def progress_after_grant():
                        if session.status.phase == "awaiting_request" and not advanced:
                            prior = case.row(1).row.revision
                            case.review.deliver(other_page, other_request,
                                FixtureBrowserCallback(1, "progress", 1, other_request.expected_bytes))
                            current = case.row(1)
                            assert current.row.revision > prior
                            assert current.row.flag.transfer is None and current.reconciliation_required
                            advanced.append(current.row.revision)
                    session.changed.connect(progress_after_grant)
                    active(session)
                    assert advanced and case.row(1).kind == "started"
                    assert case.row(0).row.flag.transfer.received_bytes == 1
                    complete(session)
                    assert session._output.read_bytes() == case.payload
                    case.review.deliver(other_page, other_request, FixtureBrowserCallback(2, "cancel"))

                elif name == "unknown_total":
                    session = create(hold_response=True, report_total=False)
                    active(session)
                    wait(lambda:session._native.totalBytes() <= 0)
                    assert session.status.reported_total_bytes is None
                    assert case.row().live_percent is None
                    complete(session)
                    session.verify(**CONFIRM)
                    assert case.row().row.flag.status == "extraction_intent_ready"

                elif name == "foreign_page":
                    session = create(hold_response=True)
                    foreign = QWebEnginePage(session._profile, session._profile)
                    # An unsolicited request before explicit start is blocked.
                    foreign.download(session._response.url, "unapproved.zip")
                    QTest.qWait(150)
                    assert not session._response.served and case.row().row.flag.transfer is None
                    gate = []
                    def inject():
                        if session.status.phase == "awaiting_request" and not gate:
                            gate.append(True)
                            foreign.download(session._response.url, "unapproved.zip")
                            wait(lambda:session.status.phase != "awaiting_request")
                    session.changed.connect(inject)
                    session.start(**CONFIRM)
                    assert session.status.phase == "refused", session.status
                    assert session.status.rejected_requests >= 1
                    assert not session._output.exists()
                    assert case.row().row.flag.transfer is None
                    session.close_review(**CONFIRM)
                    foreign.deleteLater()

                elif name == "stale_review":
                    session = create(hold_response=True)
                    gate = []
                    def change():
                        if session.status.phase == "awaiting_request" and not gate:
                            gate.append(True)
                            case.review.open_review(case.row(1).row, **CONFIRM)
                    session.changed.connect(change)
                    session.start(**CONFIRM)
                    wait(lambda:session.status.phase != "awaiting_request")
                    assert session.status.phase in ("refused", "reconciliation_required"), session.status
                    assert case.row().row.flag.transfer is None and not session._output.exists()

                elif name == "close_awaiting":
                    session = create(hold_response=True)
                    def close_before_request():
                        if session.status.phase == "awaiting_request":
                            session.close_review(**CONFIRM)
                    session.changed.connect(close_before_request)
                    session.start(**CONFIRM)
                    assert session.status.phase == "deferred"
                    assert not session._response.served and not session._output.exists()
                    assert case.row().row.flag.status == "deferred"
                    assert case.row().row.flag.transfer is None

                elif name == "changed_artifact":
                    page, request, inputs = case.prepare()
                    changed = dict(inputs, artifact=replace(inputs["artifact"], payload=b"X" * len(case.payload)))
                    session = FixtureQtDownload(case.review, page, request, **changed, hold_response=True, **DEV)
                    sessions.append(session)
                    session.start(**CONFIRM)
                    wait(lambda:session.status.phase != "awaiting_request")
                    assert session.status.phase in ("refused", "reconciliation_required"), session.status
                    assert not session._accepted_native and not session._output.exists()
                    assert case.row().row.flag.transfer is None

                elif name in ("pause_resume", "pause_cancel", "pause_unknown", "pause_two_requests"):
                    session = create(hold_response=True, report_total=name != "pause_unknown")
                    with pytest.raises(ValueError):
                        session.pause(**CONFIRM)
                    active(session)
                    native = session._native
                    wait(lambda: native.state() == module._STATE.DownloadInProgress)
                    with pytest.raises(PermissionError):
                        session.pause()
                    with pytest.raises(ValueError):
                        session.resume(**CONFIRM)
                    with patch.object(session, "_item", side_effect=ValueError("Stale fixture")):
                        with pytest.raises(ValueError, match="Stale"):
                            session.pause(**CONFIRM)
                    assert not session.status.paused and not native.isPaused()
                    before = session._watchdog.remainingTime()
                    session.pause(**CONFIRM)
                    assert session.status.pause_pending is True
                    with pytest.raises(ValueError):
                        session.pause(**CONFIRM)
                    wait(lambda: session.status.paused and native.isPaused())
                    assert not session._watchdog.isActive() and 0 < session._remaining_ms <= before
                    assert not session.can_dispose and session.status.pause_pending is None
                    with pytest.raises(ValueError):
                        session.release_response(**CONFIRM)
                    with pytest.raises(ValueError):
                        session.dispose(**CONFIRM)
                    with pytest.raises(PermissionError):
                        session.resume()
                    session.close_review(**CONFIRM)
                    assert not session.review_open and case.row().kind == "started"
                    if name == "pause_unknown":
                        assert session.status.reported_total_bytes is None
                    if name == "pause_two_requests":
                        other = create(1, hold_response=True)
                        active(other)
                        complete(other)
                        assert other.status.phase == "completed" and session.status.paused
                    if name == "pause_cancel":
                        session.cancel(**CONFIRM)
                        wait(lambda: session.status.phase == "cancelled")
                        assert case.row().row.flag.status == "cancelled" and native.isFinished()
                    else:
                        remaining = session._remaining_ms
                        session.resume(**CONFIRM)
                        with pytest.raises(ValueError):
                            session.resume(**CONFIRM)
                        wait(lambda: not session.status.paused and not native.isPaused())
                        assert session._native is native and session.status.native_request_id == native.id()
                        assert session._watchdog.isActive() and session._remaining_ms is None
                        assert session._watchdog.interval() == remaining
                        assert session._response.served
                        complete(session)
                        assert session._output.read_bytes() == case.payload
                        assert case.row().row.flag.status == "verification_pending"
                        session.verify(**CONFIRM)
                        assert case.row().row.flag.status == "extraction_intent_ready"
                    assert not session.status.paused and not session.status.cancelling
                    assert session.status.pause_pending is None and not session._watchdog.isActive()
                    with pytest.raises(ValueError):
                        session.resume(**CONFIRM)
                    with pytest.raises(ValueError):
                        session.pause(**CONFIRM)

                elif name == "cancel":
                    session = create(hold_response=True)
                    active(session)
                    with pytest.raises(ValueError):
                        session.dispose(**CONFIRM)
                    session.cancel(**CONFIRM)
                    wait(lambda:session.status.phase != "active")
                    assert session.status.phase == "cancelled" and case.row().row.flag.status == "cancelled"
                    with pytest.raises(ValueError):
                        session.verify(**CONFIRM)
                    assert case.row().row.flag.extraction_intent is None

                elif name == "tampered_file":
                    session = create(hold_response=True)
                    active(session)
                    complete(session)
                    session._output.write_bytes(b"X" * len(case.payload))
                    with pytest.raises(ValueError):
                        session.verify(**CONFIRM)
                    assert session.status.phase == "reconciliation_required"
                    assert case.row().row.flag.status == "verification_pending"
                    assert case.row().row.flag.extraction_intent is None

                elif name == "lost_start_receipt":
                    session = create(hold_response=True)
                    real = ManualDecisionReview.bind_planned_choice
                    def lost(self, *args, **kwargs):
                        real(self, *args, **kwargs)
                        raise OSError("simulated lost durable start receipt")
                    with patch.object(ManualDecisionReview, "bind_planned_choice", lost):
                        session.start(**CONFIRM)
                        wait(lambda:session.status.phase != "awaiting_request")
                    assert session.status.phase == "reconciliation_required"
                    assert case.row().reconciliation_required and not session._output.exists()
                    assert not session._accepted_native
                    with pytest.raises(ValueError):
                        session.start(**CONFIRM)

                elif name == "lost_callback_receipt":
                    session = create(hold_response=True)
                    real = DecisionJournal.record_fixture_stream_signal
                    def lost(self, *args, **kwargs):
                        real(self, *args, **kwargs)
                        raise OSError("simulated lost durable callback receipt")
                    with patch.object(DecisionJournal, "record_fixture_stream_signal", lost):
                        session.start(**CONFIRM)
                        wait(lambda:session.status.phase == "reconciliation_required")
                    assert case.row().reconciliation_required
                    assert case.row().row.flag.extraction_intent is None
                    with pytest.raises(ValueError):
                        session.verify(**CONFIRM)

                elif name == "download_restart_cancelled":
                    session = create(hold_response=True, report_total=False)
                    active(session)
                    ticket = session._download_ticket
                    assert ticket is not None and ticket.path.is_file()
                    before = case.journal.path.read_bytes()
                    result = inspect_native_download(ticket, **DEV)
                    assert result["status"] == "transferring" and result["file_observation"] == "not_inspected"
                    assert case.journal.path.read_bytes() == before
                    with pytest.raises(PermissionError):
                        inspect_native_download(ticket)
                    with pytest.raises(ValueError):
                        inspect_native_download(replace(ticket, sha256="0" * 64), **DEV)
                    session.close_review(**CONFIRM)
                    session.cancel(**CONFIRM)
                    wait(lambda: session.status.phase == "cancelled")
                    wait(lambda: session.can_dispose)
                    assert session.dispose(**CONFIRM) == session._directory
                    sessions.remove(session)
                    before = case.journal.path.read_bytes()
                    result = inspect_native_download(ticket, **DEV)
                    assert result["status"] == "cancelled" and result["last_action"] == "cancel"
                    assert result["file_observation"] == "not_inspected" and not result["session_open"]
                    assert case.journal.path.read_bytes() == before
                    # A new review for this version must never adopt the old stream.
                    case.review.open_review(case.row().row, **CONFIRM)
                    with pytest.raises(ValueError):
                        inspect_native_download(ticket, **DEV)

                elif name == "download_restart_seal_refused":
                    session = create(hold_response=True)
                    with patch.object(module, "seal_native_download", side_effect=OSError("simulated seal failure")):
                        session.start(**CONFIRM)
                        wait(lambda: session.status.phase != "awaiting_request")
                    assert session.status.phase == "reconciliation_required"
                    assert session._bound and not session._accepted_native
                    assert not session._output.exists() and session._download_ticket is None
                    assert case.row().row.flag.status == "transferring"
                    assert case.row().row.flag.extraction_intent is None
                    wait(lambda: session.can_dispose)
                    assert session.dispose(**CONFIRM) == session._directory
                    sessions.remove(session)

                elif name in ("interactive_panel", "tamper_before_enqueue"):
                    # Actual GUI controls, exact native request and generated
                    # queue dashboard; the former simulation driver is unchanged.
                    with patch.object(manual_decision_demo, "mkdtemp", lambda *, prefix: mkdtemp(prefix=prefix, dir=root)), \
                         patch.object(decision_journal, "mkdtemp", lambda *, prefix: mkdtemp(prefix=prefix, dir=root)):
                        driver = NativeManagedReviewDemo(**DEV)
                    panel = NativeManagedReviewPanel(driver, **DEV)
                    panel.resize(1250, 480)
                    panel.show()
                    try:
                        assert not panel.open_button.isEnabled()
                        panel.table.setCurrentCell(0, 0)
                        panel.open_button.click()
                        panel.candidates.setCurrentIndex(1)
                        panel.prepare_button.click()
                        assert panel.start_button.isEnabled()
                        panel.unknown_total.setChecked(True)
                        panel.start_button.click()
                        session = driver.session_for(panel.selected())
                        wait(lambda:session.status.phase == "active" and panel.release_button.isEnabled())
                        assert not panel.close()  # The entire demo cannot close during native I/O.
                        assert panel.copy_download_button.isEnabled()
                        panel.copy_download_button.click()
                        locator = QApplication.clipboard().text()
                        ticket = session._download_ticket
                        assert json.loads(locator) == {"ticket": str(ticket.path), "sha256": ticket.sha256}
                        panel.close_button.click()
                        assert not panel.selected().row.flag.session_open
                        assert panel.release_button.isEnabled()
                        panel.table.setCurrentCell(1, 0)
                        panel.open_button.click()
                        panel.close_button.click()
                        assert panel.selected().row.flag.status == "deferred"
                        panel.table.setCurrentCell(0, 0)
                        panel.release_button.click()
                        wait(lambda:session.status.phase == "completed" and panel.verify_button.isEnabled())
                        assert panel.selected().row.flag.status == "verification_pending"
                        assert not driver.generated.queue.history()
                        panel.verify_button.click()
                        assert panel.selected().row.flag.status == "extraction_intent_ready"
                        panel.prepare_queue_button.click()
                        assert panel.selected().row.flag.status == "extraction_queue_prepared"
                        assert not driver.generated.queue.history()
                        if name == "tamper_before_enqueue":
                            session._output.write_bytes(b"Z" * len(driver.generated.payload))
                            panel.enqueue_button.click()
                            assert session.status.phase == "reconciliation_required"
                            assert not driver.generated.queue.history()
                            assert not panel.enqueue_button.isEnabled()
                        else:
                            panel.enqueue_button.click()
                            assert panel.selected().row.flag.status == "extraction_queued"
                            assert len(driver.generated.queue.history()) == 1
                            assert "1 recorded job" in panel.queue_feedback.text()
                            assert not driver.generated.reservations.outstanding
                        assert driver.generated.unchanged()
                        decision_path = driver.generated.demo.journal.path
                        original_decision = decision_path.read_bytes()
                        assert panel.close()
                        assert session._output.is_file() and ticket.path.is_file()
                        assert session._directory in driver.retained_directories
                        assert decision_path.parent in driver.retained_directories
                        assert json.loads(driver.retained_download_locators[0]) == json.loads(locator)
                        result = inspect_native_download(ticket, **DEV)
                        assert result["status"] == ("extraction_queue_prepared" if name == "tamper_before_enqueue"
                                                     else "extraction_queued")
                        assert result["queue_observation"]["status"] == ("not_inserted" if name == "tamper_before_enqueue"
                                                                       else "acknowledged")
                        assert result["file_observation"] == ("differs_or_unavailable" if name == "tamper_before_enqueue"
                                                                else "matches_plan")
                        assert decision_path.read_bytes() == original_decision
                        recovery = NativeRestartRecoveryPanel(**DEV)
                        recovery.locator.setPlainText(locator)
                        assert recovery.inspect()
                        wait(lambda: not recovery.busy)
                        assert "Historical generated download" in recovery.report.toPlainText(), recovery.status.text()
                        assert not recovery.acknowledge_button.isEnabled() and not recovery.step_button.isEnabled()
                        assert "not live" in recovery.report.toPlainText()
                        assert not recovery.acknowledge() and not recovery.run_step()
                        assert decision_path.read_bytes() == original_decision
                        recovery.close()
                        recovery.deleteLater()

                    finally:
                        # Keep failures deterministic rather than abandoning Qt.
                        for native in list(driver._sessions.values()):
                            if native.status.phase == "active":
                                native.cancel(**CONFIRM)
                            elif native.status.phase == "awaiting_request":
                                native.close_review(**CONFIRM)
                            wait(lambda:native.can_dispose)
                        driver.close()
                        if not panel._closing:
                            panel.close()
                        driver.deleteLater()
                        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                        app.processEvents()

                elif name == "existing_target":
                    session = create()
                    session._output.write_bytes(b"unowned generated test obstruction")
                    with pytest.raises(ValueError):
                        session.start(**CONFIRM)
                    assert not session._response.served and not session._accepted_native
                    assert case.row().row.flag.transfer is None
                    assert session._output.read_bytes() == b"unowned generated test obstruction"
                    session.close_review(**CONFIRM)
                    retained = session.dispose(**CONFIRM)
                    sessions.remove(session)
                    assert retained == session._directory
                    assert session._output.read_bytes() == b"unowned generated test obstruction"

                else:
                    raise ValueError("Unknown native test case")
            finally:
                close_all()
        case.tearDown()
    finally:
        case.doCleanups()
    print(f"PASS {name}", flush=True)


if __name__ == "__main__":
    if sys.argv[1] == "--abrupt-download":
        scoped = sys.argv[4] if len(sys.argv) > 4 else "0"
        _abrupt_download(sys.argv[2], sys.argv[3], scoped in ("1", "2"), gated=scoped == "2")
    elif sys.argv[1] == "--ack-abrupt-queue":
        _ack_abrupt_queue(sys.argv[2])
    else:
        _run(sys.argv[1])
