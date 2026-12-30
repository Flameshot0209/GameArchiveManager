"""Synthetic demo creates no real library dependency."""
import pytest
from game_archive_manager.library.manual_decision_demo import create_demo
from game_archive_manager.library.manual_decision_review import ManualDecisionReview
from game_archive_manager.library.pending_download_review import read_pending_snapshot


def test_demo_requires_opt_in_and_keeps_independent_pending_version():
    with pytest.raises(PermissionError):
        create_demo()
    demo = create_demo(development_mode=True)
    controller = ManualDecisionReview(demo.journal, development_mode=True)
    view = controller.capture()
    assert {row.flag.status for row in view.rows} == {"needs_review", "deferred"}
    assert len(view.rows) == 2 and all(len(row.search.selection.decisions) == 2 for row in view.rows)
    snapshot = demo.journal.snapshot(development_mode=True)
    pending = read_pending_snapshot(demo.library_path, platform="PS2", development_mode=True)
    assert set(pending.pending_version_ids) - set(snapshot.excluded_version_ids) == {demo.unflagged_version_id}
    assert demo.library_unchanged()
