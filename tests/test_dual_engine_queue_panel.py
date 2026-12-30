"""Offscreen Qt queue controls; temporary generated fixtures only."""
from threading import Event
from time import monotonic, sleep

import pytest
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest
from PySide6.QtCore import Qt

from game_archive_manager.library.dual_engine_queue_panel import SyntheticQueuePanel
from game_archive_manager.library import dual_engine_queue_session as queue_module
from test_dual_engine_controller import make
from test_dual_engine_lifetime_gate import dual
from test_persistent_job_journal import journal, queue
from test_persistent_storage_reservations import store
from test_dual_engine_planner import request
from test_storage_reservation import B


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def until(predicate, seconds=30):
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        if predicate():
            return
        # Deliver Qt timer events, then yield the Python GIL to the control
        # and file-worker threads. A native QTest.qWait loop can starve them.
        QApplication.processEvents()
        sleep(.01)
    pytest.fail("Qt queue fixture did not reach expected boundary")


def click(button):
    assert button.isEnabled()
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)


@pytest.fixture
def panel(app, dual, journal, store):
    controller, dc, xc = make(dual, journal, store)
    p = SyntheticQueuePanel(controller, development_mode=True)
    p.show()
    yield p, controller, dc, xc
    until(lambda: controller.status.operation is None)
    if not controller.status.closed:
        p.close()
        until(lambda: controller.status.closed)
    p.close()
    p.deleteLater()
    app.processEvents()


def review(p, c):
    click(p.review_button)
    until(lambda: c.status.operation is None)


def run(p, c):
    review(p, c)
    assert not p.run_button.isEnabled()
    p.run_confirmation.setChecked(True)
    click(p.run_button)
    until(lambda: c.status.phase == "awaiting_settlement")


def test_explicit_gui_batch_and_settlement(panel, journal, store):
    p, c, dc, xc = panel
    before = journal.history(), store.history()
    review(p, c)
    assert (journal.history(), store.history()) == before
    details = p.details.toPlainText()
    assert "Proposed: download / download" in details
    assert "Proposed: extract / extract" in details
    assert "Journal revision:" in details and "Reservation revision:" in details
    assert "Logical volume IDs" in details and "not live free space" in details
    for claim in (dc, xc):
        assert claim.reservation_id in details
        for role in ("download", "output", "scratch"):
            budget = getattr(claim.demand, role)
            assert f"{role}: {budget.bytes_required} bytes | volume {budget.volume_id}" in details
    assert not p.run_button.isEnabled()
    p.run_confirmation.setChecked(True)
    click(p.run_button)
    until(lambda: c.status.phase == "awaiting_settlement")
    assert store.outstanding == (dc, xc)
    click(p.settlement_button)
    until(lambda: c.status.operation is None)
    assert not p.release_button.isEnabled()
    details = p.details.toPlainText()
    for item in p._settlement.items:
        assert item.ownership.attempt_id in details
        assert f"stop revision {item.stop_revision}" in details
    p.stopped_confirmation.setChecked(True)
    p.release_confirmation.setChecked(True)
    assert not p.release_button.isEnabled()
    p.reason.setText("Fixture writers independently stopped")
    click(p.release_button)
    until(lambda: c.status.phase == "ready")
    assert not store.outstanding
    assert "Acknowledgements: 2" in p.details.toPlainText()
    review(p, c)
    assert "complete" in p.details.toPlainText()
    assert not p.run_button.isEnabled()


def test_busy_close_refuses_without_blocking_and_pause_is_available(panel, store, monkeypatch):
    p, c, dc, xc = panel
    ready, proceed = Event(), Event()
    original = queue_module.run_reviewed_batch

    def barrier(*args, **kwargs):
        ready.set()
        if not proceed.wait(20):
            raise RuntimeError("Fixture barrier expired")
        return original(*args, **kwargs)

    monkeypatch.setattr(queue_module, "run_reviewed_batch", barrier)
    review(p, c)
    p.run_confirmation.setChecked(True)
    click(p.run_button)
    try:
        until(ready.is_set)
        assert not p.review_button.isEnabled() and not p.close_button.isEnabled()
        assert not p.close()
        assert "outstanding" in p.error_label.text()
        click(p.pause_button)
        assert c.status.pause_requested
        assert store.outstanding == (dc, xc)
    finally:
        proceed.set()
    until(lambda: c.status.phase == "awaiting_settlement")
    assert p.settlement_button.isEnabled()
    assert not p.resume_button.isEnabled()


def test_pause_invalidates_review_and_resume_requires_fresh_review(panel, journal, store):
    p, c, dc, xc = panel
    review(p, c)
    p.run_confirmation.setChecked(True)
    click(p.pause_button)
    before = journal.history(), store.history()
    assert not p.run_button.isEnabled() and not p.run_confirmation.isChecked()
    assert "earlier batch review is invalid" in p.details.toPlainText()
    click(p.resume_button)
    until(lambda: c.status.operation is None)
    assert not p.run_button.isEnabled()
    review(p, c)
    assert not p.run_button.isEnabled()
    assert (journal.history(), store.history()) == before


def test_stale_review_visible_error_no_mutation(panel, journal, store):
    p, c, dc, xc = panel
    review(p, c)
    queue(journal, request("later", B), "extract")
    before = journal.history(), store.history()
    p.run_confirmation.setChecked(True)
    click(p.run_button)
    until(lambda: c.status.phase == "review_required")
    assert "ValueError:" in p.error_label.text()
    assert "No current confirmation" in p.details.toPlainText()
    assert not p.run_button.isEnabled()
    assert (journal.history(), store.history()) == before


def test_close_unsettled_batch_preserves_claims(panel, journal, store):
    p, c, dc, xc = panel
    run(p, c)
    before = journal.history(), store.history()
    click(p.close_button)
    until(lambda: c.status.closed)
    assert store.outstanding == (dc, xc)
    assert (journal.history(), store.history()) == before
    assert not p._timer.isActive()
    assert not p.isVisible()


def test_explicit_development_gate(app, dual, journal, store):
    controller, _, _ = make(dual, journal, store)
    from test_dual_engine_controller import execute
    try:
        with pytest.raises(PermissionError):
            SyntheticQueuePanel(controller)
    finally:
        execute(controller, "close")
