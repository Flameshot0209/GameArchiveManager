"""Offscreen linked Qt panel tests using generated synthetic pairs only."""
from threading import Event

import pytest
from PySide6.QtWidgets import QApplication

from game_archive_manager.library.dual_linked_queue_panel import SyntheticLinkedQueuePanel
from game_archive_manager.library.dual_linked_queue_session import ReviewedLinkedQueueSession
from test_dual_engine_controller import execute
from test_dual_engine_queue_panel import app, until, click
from test_dual_linked_queue_controller import make
from test_dual_engine_lifetime_gate import dual
from test_persistent_job_journal import journal, queue
from test_persistent_storage_reservations import store
from test_dual_engine_planner import request


@pytest.fixture
def panel(app, dual, journal, store):
    c = make(dual, journal, store, count=2)
    p = SyntheticLinkedQueuePanel(c, development_mode=True)
    p.show()
    yield p, c
    until(lambda: c.status.operation is None)
    if not c.status.closed:
        p.close()
        until(lambda: c.status.closed)
    p.close()
    p.deleteLater()
    QApplication.processEvents()


def review(p, c, stage):
    click(p.review_button)
    until(lambda: c.status.operation is None)
    assert f"Review: {stage}" in p.details.toPlainText()
    assert not p.run_button.isEnabled() and not p.release_button.isEnabled()


def dispatch(p, c, stage, next_stage):
    review(p, c, stage)
    p.run_confirmation.setChecked(True)
    click(p.run_button)
    until(lambda: c.status.operation is None)
    assert c.status.stage == next_stage, p.error_label.text()
    assert not p.run_button.isEnabled() and not p.release_button.isEnabled()
    assert not p.run_confirmation.isChecked()


def settle(p, c, stage, next_stage):
    review(p, c, stage)
    assert "Settlement target:" in p.details.toPlainText()
    assert "Attempt:" in p.details.toPlainText()
    assert not p.run_confirmation.isEnabled()
    p.stopped_confirmation.setChecked(True)
    p.release_confirmation.setChecked(True)
    assert not p.release_button.isEnabled()
    p.reason.setText("Independent fixture attestation")
    click(p.release_button)
    until(lambda: c.status.operation is None)
    assert c.status.stage == next_stage, p.error_label.text()
    assert "Confirmed releases: 1" in p.details.toPlainText()
    assert "Acknowledgements: 1" in p.details.toPlainText()
    assert not p.stopped_confirmation.isChecked()
    assert not p.release_confirmation.isChecked()
    assert not p.reason.text()


def test_two_pairs_end_to_end_with_separate_confirmations(panel, journal, store):
    p, c = panel
    initial = journal.history(), store.history()
    review(p, c, "download_ready")
    assert (journal.history(), store.history()) == initial
    details = p.details.toPlainText()
    assert "Download: download-0" in details and "Extraction: extract-0" in details
    assert "Journal revision:" in details and "Reservation revision:" in details
    assert "not live free space" in details
    for claim in store.outstanding[:2]:
        assert claim.reservation_id in details
        for role in ("download", "output", "scratch"):
            b = getattr(claim.demand, role)
            assert f"{role}: {b.bytes_required} bytes | volume {b.volume_id}" in details
    for i in range(2):
        dispatch(p, c, "download_ready", "publication_required")
        assert len(store.outstanding) == 4 - 2*i
        dispatch(p, c, "publication_required", "download_settlement_required")
        assert len(store.outstanding) == 4 - 2*i
        settle(p, c, "download_settlement_required", "extraction_ready")
        assert len(store.outstanding) == 3 - 2*i
        dispatch(p, c, "extraction_ready", "extraction_settlement_required")
        settle(p, c, "extraction_settlement_required", "download_ready" if i == 0 else "complete")
        assert c.status.completed_pairs == i + 1
    review(p, c, "complete")
    assert not store.outstanding
    assert "completed pairs: 2" in p.status_label.text()


def test_pause_invalidates_dispatch_and_resume_requires_review(panel, journal, store):
    p, c = panel
    review(p, c, "download_ready")
    p.run_confirmation.setChecked(True)
    before = journal.history(), store.history()
    click(p.pause_button)
    assert not p.run_button.isEnabled() and not p.run_confirmation.isChecked()
    assert "invalid" in p.details.toPlainText()
    review(p, c, "paused")
    click(p.resume_button)
    until(lambda: c.status.operation is None)
    assert not p.run_button.isEnabled() and not c.status.pause_requested
    review(p, c, "download_ready")
    assert (journal.history(), store.history()) == before


def test_busy_close_and_pause_race(panel, store, monkeypatch):
    p, c = panel
    ready, proceed = Event(), Event()
    original = ReviewedLinkedQueueSession.review_next

    def hold(self):
        result = original(self)
        ready.set()
        if not proceed.wait(20):
            raise RuntimeError("Fixture barrier expired")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(ReviewedLinkedQueueSession, "review_next", hold)
        click(p.review_button)
        try:
            until(ready.is_set)
            assert not p.close_button.isEnabled() and not p.review_button.isEnabled()
            assert not p.close()
            assert "outstanding" in p.error_label.text()
            click(p.pause_button)
            assert c.status.pause_requested
            assert len(store.outstanding) == 4
        finally:
            proceed.set()
        until(lambda: c.status.operation is None)
    assert "Returned dispatch review is invalid" in p.details.toPlainText()
    assert not p.run_button.isEnabled()


def test_paused_settlement_remains_explicit(panel, journal, store):
    p, c = panel
    dispatch(p, c, "download_ready", "publication_required")
    dispatch(p, c, "publication_required", "download_settlement_required")
    review(p, c, "download_settlement_required")
    before = journal.history(), store.history()
    click(p.pause_button)
    assert "Settlement target: download-0" in p.details.toPlainText()
    p.reason.setText("Independent fixture review")
    p.stopped_confirmation.setChecked(True)
    assert not p.release_button.isEnabled()
    assert (journal.history(), store.history()) == before
    p.release_confirmation.setChecked(True)
    click(p.release_button)
    until(lambda: c.status.operation is None)
    assert c.status.stage == "extraction_ready" and c.status.pause_requested
    assert len(store.outstanding) == 3
    review(p, c, "paused")


def test_stale_review_failure_visible_and_no_mutation(panel, journal, store):
    p, c = panel
    review(p, c, "download_ready")
    queue(journal, request("unrelated"), "download")
    before = journal.history(), store.history()
    p.run_confirmation.setChecked(True)
    click(p.run_button)
    until(lambda: c.status.operation is None)
    assert c.status.stage == "review_required"
    assert "ValueError:" in p.error_label.text()
    assert "No current confirmation" in p.details.toPlainText()
    assert not p.run_button.isEnabled() and not p.release_button.isEnabled()
    assert (journal.history(), store.history()) == before


def test_close_preserves_unsettled_claims(panel, journal, store):
    p, c = panel
    dispatch(p, c, "download_ready", "publication_required")
    before = journal.history(), store.history()
    click(p.close_button)
    until(lambda: c.status.closed)
    assert len(store.outstanding) == 4
    assert (journal.history(), store.history()) == before
    assert not p._timer.isActive() and not p.isVisible()


def test_development_opt_in(app, dual, journal, store):
    c = make(dual, journal, store)
    try:
        with pytest.raises(PermissionError):
            SyntheticLinkedQueuePanel(c)
    finally:
        execute(c, "close")


def test_acknowledgement_gap_visible_no_automatic_retry(panel, journal, store, monkeypatch):
    p, c = panel
    dispatch(p, c, "download_ready", "publication_required")
    dispatch(p, c, "publication_required", "download_settlement_required")
    review(p, c, "download_settlement_required")
    before = journal.history(), store.history()
    original = journal.confirm

    def refuse(preview, **kwargs):
        if preview.event.action == "ack_release":
            raise RuntimeError("Fixture acknowledgement failed")
        return original(preview, **kwargs)

    monkeypatch.setattr(journal, "confirm", refuse)
    p.stopped_confirmation.setChecked(True)
    p.release_confirmation.setChecked(True)
    p.reason.setText("Fixture independent attestation")
    click(p.release_button)
    until(lambda: c.status.operation is None)
    assert c.status.stage == "review_required"
    assert "Fixture acknowledgement failed" in p.error_label.text()
    assert "Last retained result (not a new success)" in p.details.toPlainText()
    assert "validated_final" in p.details.toPlainText()
    assert not p.review_button.isEnabled() and not p.release_button.isEnabled()
    assert journal.history() == before[0]
    assert len(store.history()) == len(before[1]) + 1
    assert len(store.outstanding) == 3
    assert sum(j.state == "stopped" for j in journal.jobs) == 1


def test_post_transfer_error_displays_retained_result(panel, journal, store, monkeypatch):
    from game_archive_manager.library.dual_linked_download_run import ReviewedLinkedDownloadRun

    p, c = panel
    review(p, c, "download_ready")
    original = ReviewedLinkedDownloadRun.confirm

    def append_after(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        assert result.stage == "publication_required"
        queue(journal, request("unexpected-after-download"), "download")
        return result

    before = journal.history(), store.history()
    monkeypatch.setattr(ReviewedLinkedDownloadRun, "confirm", append_after)
    p.run_confirmation.setChecked(True)
    click(p.run_button)
    until(lambda: c.status.operation is None)
    assert c.status.stage == "review_required"
    assert "ValueError:" in p.error_label.text()
    assert "Last retained result (not a new success)" in p.details.toPlainText()
    assert "publication_required" in p.details.toPlainText()
    assert not p.run_button.isEnabled() and not p.release_button.isEnabled()
    assert len(journal.history()) == len(before[0]) + 3
    assert store.history() == before[1] and len(store.outstanding) == 4


def test_demo_fresh_generated_roots_and_real_panel_actions(app, tmp_path, monkeypatch):
    from tempfile import mkdtemp
    from pathlib import Path
    from game_archive_manager.library import dual_linked_queue_demo as demo_module

    monkeypatch.setattr(demo_module, "mkdtemp",
                        lambda *, prefix: mkdtemp(prefix=prefix, dir=tmp_path))
    first = demo_module.create_demo(development_mode=True)
    second = demo_module.create_demo(development_mode=True)
    p = None
    try:
        assert first.root != second.root
        for demo in (first, second):
            assert demo.root.parent == tmp_path.resolve()
            assert demo.store.store.path.is_relative_to(demo.root)
            assert demo.journal.store.path.is_relative_to(demo.root)
            assert len(demo.store.outstanding) == 4
            assert all(j.state == "reserved" for j in demo.journal.jobs)
            with pytest.raises(RuntimeError, match="collect completion"):
                demo.close()
        before = second.journal.history(), second.store.history()
        p = SyntheticLinkedQueuePanel(first.controller, development_mode=True)
        p.show()
        c = first.controller
        review(p, c, "download_ready")
        assert "Download: demo-download-1" in p.details.toPlainText()
        assert "Extraction: demo-extract-1" in p.details.toPlainText()
        dispatch(p, c, "download_ready", "publication_required")
        dispatch(p, c, "publication_required", "download_settlement_required")
        settle(p, c, "download_settlement_required", "extraction_ready")
        dispatch(p, c, "extraction_ready", "extraction_settlement_required")
        settle(p, c, "extraction_settlement_required", "download_ready")
        assert c.status.completed_pairs == 1 and len(first.store.outstanding) == 2
        assert (second.journal.history(), second.store.history()) == before
        click(p.close_button)
        until(lambda: c.status.closed)
    finally:
        if p is not None:
            until(lambda: first.controller.status.operation is None)
            if not first.controller.status.closed:
                p.close()
                until(lambda: first.controller.status.closed)
            p.deleteLater()
            QApplication.processEvents()
        for demo in (first, second):
            if not demo.controller.status.closed:
                execute(demo.controller, "close")
            demo.close()
    assert first.root.is_dir() and second.root.is_dir()
    assert first.store.store.path.is_file() and second.store.store.path.is_file()


def test_demo_refuses_missing_opt_in_and_cli_paths_before_creating_files(monkeypatch):
    from game_archive_manager.library import dual_linked_queue_demo as demo_module

    def forbidden(**kwargs):
        pytest.fail("Unapproved demo must not create a directory")

    monkeypatch.setattr(demo_module, "mkdtemp", forbidden)
    with pytest.raises(PermissionError):
        demo_module.create_demo()
    for argv in ([], ["--development-mode", "--path", "D:\\real-archive"]):
        with pytest.raises(SystemExit) as exc:
            demo_module.main(argv)
        assert exc.value.code == 2


def test_demo_standalone_entrypoint_starts_event_loop_and_closes_without_dispatch(tmp_path):
    """Exercise the real main() and Qt event loop in a separate offscreen process."""
    import os
    from pathlib import Path
    import subprocess
    import sys
    import textwrap

    script = textwrap.dedent("""
        import sys
        from pathlib import Path
        from tempfile import mkdtemp
        from PySide6.QtCore import QTimer
        from game_archive_manager.library import dual_linked_queue_demo as demo

        parent = Path(sys.argv[1]).resolve()
        original_create = demo.create_demo
        original_show = demo.SyntheticLinkedQueuePanel.show
        created = []
        demo.mkdtemp = lambda *, prefix: mkdtemp(prefix=prefix, dir=parent)

        def capture(**kwargs):
            result = original_create(**kwargs)
            created.append((result, result.journal.history(), result.store.history()))
            return result

        def show_and_close(panel):
            original_show(panel)
            QTimer.singleShot(0, panel.close)

        demo.create_demo = capture
        demo.SyntheticLinkedQueuePanel.show = show_and_close
        code = demo.main(["--development-mode"])
        assert code == 0 and len(created) == 1
        record, jobs, claims = created[0]
        assert record.controller.status.closed
        assert record.controller.status.completed_pairs == 0
        assert len(jobs) == 8 and all(e.action in ("queue", "bind") for e in jobs)
        assert len(claims) == 4 and all(e.action == "admit" for e in claims)
        assert record.root.parent == parent and record.root.is_dir()
        assert record.store.store.path.is_file() and record.journal.store.path.is_file()
        from game_archive_manager.library.persistent_storage_reservations import PersistentStorageReservations
        from game_archive_manager.library.persistent_job_journal import PersistentJobJournal
        ledger = PersistentStorageReservations.open(record.store.store, record.store.store.scope,
                                                   development_mode=True)
        journal = None
        try:
            journal = PersistentJobJournal.open(record.journal.store, ledger, development_mode=True)
            assert journal.history() == jobs and ledger.history() == claims
            assert len(ledger.outstanding) == 4
        finally:
            if journal is not None:
                journal.close()
            ledger.close()
        print("DEMO_EVENT_LOOP_CLOSED", flush=True)
    """)
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run([sys.executable, "-B", "-c", script, str(tmp_path)],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "Retained synthetic fixture directory:" in result.stdout
    assert "DEMO_EVENT_LOOP_CLOSED" in result.stdout
    roots = tuple(Path(tmp_path).glob("gam-linked-visual-demo-*"))
    assert len(roots) == 1 and roots[0].is_dir()


def test_demo_module_smoke_command_without_monkeypatching(tmp_path):
    import os
    import subprocess
    import sys

    # The actual module CLI must create only a new fixture root in the
    # subprocess's disposable temp directory and exit without dispatch.
    env = dict(os.environ, TMP=str(tmp_path), TEMP=str(tmp_path),
               TMPDIR=str(tmp_path), PYTHONDONTWRITEBYTECODE="1",
               QT_QPA_PLATFORM="offscreen")
    cmd = [sys.executable, "-B", "-m",
           "game_archive_manager.library.dual_linked_queue_demo"]
    refused = subprocess.run(cmd + ["--smoke"], env=env,
                             capture_output=True, text=True, timeout=30)
    assert refused.returncode == 2
    assert not tuple(tmp_path.glob("gam-linked-visual-demo-*"))
    result = subprocess.run(cmd + ["--development-mode", "--smoke"],
                            env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "LINKED_DEMO_SMOKE_PASSED" in result.stdout
    roots = tuple(tmp_path.glob("gam-linked-visual-demo-*"))
    assert len(roots) == 1 and roots[0].is_dir()
    assert str(roots[0]) in result.stdout
    assert tuple(roots[0].rglob("*.sqlite3"))
