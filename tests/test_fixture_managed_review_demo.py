"""Interactive generated scenario, never a real browser or download."""
from tempfile import mkdtemp
from unittest.mock import patch

import pytest

from game_archive_manager.library import decision_journal, manual_decision_demo
from game_archive_manager.library.fixture_managed_review_demo import GeneratedManagedReviewDemo, create_panel
from test_fixture_managed_progress_panel import app


@pytest.fixture
def driver(tmp_path):
    def generated_directory(*, prefix):
        return mkdtemp(prefix=prefix, dir=tmp_path)
    with patch.object(manual_decision_demo, "mkdtemp", generated_directory), \
         patch.object(decision_journal, "mkdtemp", generated_directory):
        demo = GeneratedManagedReviewDemo(development_mode=True)
    try:
        yield demo
        assert demo.unchanged()
    finally:
        demo.close()


def test_explicit_generated_demo_opt_in(driver, app):
    with pytest.raises(PermissionError):
        GeneratedManagedReviewDemo()
    with pytest.raises(PermissionError):
        create_panel(driver)


def test_interactive_saved_review_to_closed_active_to_verification(driver, app):
    panel = create_panel(driver, development_mode=True)
    try:
        assert not panel.open_button.isEnabled()
        panel.progress.table.setCurrentCell(0, 0)
        assert panel.open_button.isEnabled()
        panel.open_button.click()
        assert panel.candidates.count() == 2 and not panel.prepare_button.isEnabled()
        panel.candidates.setCurrentIndex(1)
        panel.prepare_button.click()
        assert panel.selected().kind == "prepared" and panel.start_button.isEnabled()
        panel.start_button.click()
        assert panel.selected().kind == "started"
        panel.signal_buttons["progress"].click()
        assert panel.selected().live_percent is None
        panel.close_button.click()
        assert panel.selected().kind == "started" and not panel.selected().row.flag.session_open
        assert panel.signal_buttons["progress"].isEnabled()
        panel.progress.table.setCurrentCell(1, 0)
        panel.open_button.click()
        panel.candidates.setCurrentIndex(0)
        panel.prepare_button.click()
        panel.close_button.click()
        assert panel.selected().row.flag.status == "deferred"
        panel.progress.table.setCurrentCell(0, 0)
        panel.signal_buttons["progress"].click()
        assert panel.selected().live_percent is not None
        panel.signal_buttons["complete"].click()
        assert panel.selected().row.flag.status == "verification_pending"
        assert not panel.signal_buttons["complete"].isEnabled()
        assert panel.selected().row.flag.extraction_intent is None
        assert not driver.queue.history()
        assert panel.verify_button.isEnabled() and not panel.enqueue_button.isEnabled()
        panel.verify_button.click()
        assert panel.selected().row.flag.status == "extraction_intent_ready"
        assert not driver.queue.history()
        assert panel.prepare_queue_button.isEnabled()
        panel.prepare_queue_button.click()
        assert panel.selected().row.flag.status == "extraction_queue_prepared"
        assert not driver.queue.history()
        assert panel.enqueue_button.isEnabled()
        panel.enqueue_button.click()
        assert panel.selected().row.flag.status == "extraction_queued"
        assert len(driver.queue.history()) == 1
        assert len(driver.queue_view().rows(kind="extract")) == 1
        assert "1 recorded job" in panel.queue_feedback.text()
        assert not driver.reservations.outstanding
        assert not panel.enqueue_button.isEnabled()
        assert panel.progress.table.item(1, 2).text() == "Decide later"
    finally:
        panel.close()


def test_stale_preparation_can_be_discarded_without_binding(driver, app):
    panel = create_panel(driver, development_mode=True)
    try:
        panel.progress.table.setCurrentCell(0, 0)
        panel.open_button.click()
        panel.candidates.setCurrentIndex(0)
        panel.prepare_button.click()
        panel.progress.table.setCurrentCell(1, 0)
        panel.open_button.click()
        panel.progress.table.setCurrentCell(0, 0)
        assert panel.selected().kind == "reconciliation_required"
        assert not panel.start_button.isEnabled()
        assert panel.discard_button.isEnabled()
        panel.discard_button.click()
        assert panel.selected().can_prepare
        assert panel.selected().row.flag.transfer is None
    finally:
        panel.close()

def test_verification_and_queue_are_separate_exact_actions(driver, app):
    def row():
        return driver.controller.capture().rows[0]
    driver.open_review(row())
    driver.prepare(row(), "candidate-0-0")
    driver.start(row())
    with pytest.raises(ValueError):
        driver.verify(row())
    driver.signal(row(), "complete")
    with pytest.raises(ValueError):
        driver.prepare_queue(row())
    assert not driver.queue.history()
    driver.verify(row())
    verified = row()
    driver.prepare_queue(verified)
    with pytest.raises(ValueError):
        driver.enqueue(verified)
    assert not driver.queue.history()
    driver.enqueue(row())
    driver.enqueue(row())
    assert len(driver.queue.history()) == 1
    assert not driver.reservations.outstanding
