"""Development-only Qt view uses generated historical decisions, not workers."""
import pytest
from game_archive_manager.library.manual_decision_demo import create_demo
from game_archive_manager.library.manual_decision_review import ManualDecisionReview
from game_archive_manager.library.manual_decision_panel import ManualDecisionPanel
from test_dual_engine_queue_panel import app


@pytest.fixture
def demo():
    return create_demo(development_mode=True)


@pytest.fixture
def controller(demo):
    return ManualDecisionReview(demo.journal, development_mode=True)


def test_explicit_selection_and_close_retains_flag(controller, demo, app):
    with pytest.raises(PermissionError):
        ManualDecisionPanel(controller)
    panel = ManualDecisionPanel(controller, development_mode=True)
    try:
        assert panel.table.rowCount() == 2 and not panel.open_button.isEnabled()
        panel.table.setCurrentCell(0, 0)
        panel.open_button.click()
        window = panel._window
        assert window is not None and window.candidates.rowCount() == 2
        assert not window.choose_button.isEnabled() and not panel.open_button.isEnabled()
        window.candidates.setCurrentCell(0, 0)
        before = demo.journal.path.read_bytes()
        assert window.choose_button.isEnabled()
        window.choose_button.click()
        assert "No transfer started" in window.feedback.text()
        assert before == demo.journal.path.read_bytes()
        window.close_button.click()
        assert panel._window is None
        assert all(row.flag.status == "deferred" for row in controller.capture().rows)
        assert demo.library_unchanged()
    finally:
        panel.close()


def test_existing_session_resumes_without_new_journal_write(controller, demo, app):
    row = controller.capture().rows[0]
    opened = controller.open_saved_search(row, confirmed=True)
    before = demo.journal.path.read_bytes()
    panel = ManualDecisionPanel(controller, development_mode=True)
    try:
        index = next(i for i, r in enumerate(panel._rows) if r.flag.flag_id == opened.flag.flag_id)
        panel.table.setCurrentCell(index, 0)
        assert panel.open_button.text() == "Resume saved review"
        panel.open_button.click()
        assert panel._window._row.flag.session_id == opened.flag.session_id
        assert before == demo.journal.path.read_bytes()
        panel._window.close_button.click()
        assert panel._window is None and demo.library_unchanged()
    finally:
        panel.close()


def test_stale_close_requires_second_explicit_confirmation(controller, demo, app):
    panel = ManualDecisionPanel(controller, development_mode=True)
    try:
        panel.table.setCurrentCell(0, 0)
        panel.open_button.click()
        window = panel._window
        other = next(row for row in controller.capture().rows if row.flag.flag_id != window._row.flag.flag_id)
        controller.open_saved_search(other, confirmed=True)
        before = demo.journal.path.read_bytes()
        assert not window.close()
        assert "close again" in window.feedback.text()
        assert before == demo.journal.path.read_bytes()
        assert window.close()
        assert panel._window is None and demo.library_unchanged()
    finally:
        panel.close()
