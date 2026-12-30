"""Qt offscreen coverage of generated progress evidence, not Windows acceptance."""
from unittest.mock import patch

import pytest
from PySide6.QtWidgets import QApplication, QProgressBar

from game_archive_manager.library.fixture_browser_bridge import FixtureBrowserCallback
from game_archive_manager.library.fixture_managed_progress_panel import FixtureManagedProgressPanel
from game_archive_manager.library.fixture_managed_review import FixtureManagedReview
import test_fixture_managed_review as fixture


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def scenario():
    case = fixture.FixtureManagedReviewTests(methodName="test_synthetic_only_and_capture_is_read_only")
    case.setUp()
    try:
        yield case
        case.tearDown()
    finally:
        case.doCleanups()


def test_unknown_total_then_known_closed_progress_and_independent_transfer(scenario, app):
    review = scenario.review
    with pytest.raises(PermissionError):
        FixtureManagedProgressPanel(review)
    panel = FixtureManagedProgressPanel(review, development_mode=True)
    try:
        assert panel.table.rowCount() == 2
        page, request = scenario.start()
        review.deliver(page, request, FixtureBrowserCallback(1, "progress", 10))
        assert panel.refresh()
        bar = panel.table.cellWidget(0, 5)
        assert isinstance(bar, QProgressBar) and bar.maximum() == 0
        review.close_page(page, confirmed=True)
        other, other_request = scenario.start(1)
        review.deliver(other, other_request, FixtureBrowserCallback(1, "progress", 5))
        review.deliver(page, request, FixtureBrowserCallback(2, "progress", 30, request.expected_bytes))
        panel.refresh_button.click()
        assert panel.table.item(0, 3).text() == "Closed"
        assert panel.table.cellWidget(0, 5).maximum() == 1000
        assert panel.table.cellWidget(1, 5).maximum() == 0
        review.deliver(page, request, FixtureBrowserCallback(3, "complete", request.expected_bytes,
                                                             request.expected_bytes))
        panel.refresh()
        assert panel.table.item(0, 2).text() == "Verification pending"
        assert panel.table.cellWidget(0, 5).value() == 1000
        assert "not proof of verification" in panel.feedback.text()
    finally:
        panel.close()


def test_restart_and_capture_failure_remove_live_indicators(scenario, app):
    page, request = scenario.start()
    scenario.review.deliver(page, request, FixtureBrowserCallback(1, "progress", 10, request.expected_bytes))
    restarted = FixtureManagedReview(scenario.journal, development_mode=True)
    panel = FixtureManagedProgressPanel(restarted, development_mode=True)
    try:
        assert panel.table.item(0, 1).text() == "Reconciliation required"
        assert panel.table.cellWidget(0, 5) is None
        assert panel.table.item(0, 5).text() == "Not live / unknown"
        with patch.object(restarted, "capture", side_effect=ValueError("changed evidence")):
            assert panel.refresh() is False
            assert panel.table.rowCount() == 0
            assert panel.snapshot is None
            assert "Progress unavailable" in panel.feedback.text()
        assert panel.refresh()
        assert panel.table.rowCount() == 2
    finally:
        panel.close()
