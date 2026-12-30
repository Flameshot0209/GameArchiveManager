"""Qt smoke/regression tests for the independent, read-only review GUI."""
import hashlib
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

APP = QApplication.instance() or QApplication([])
from PySide6.QtCore import Qt

from game_archive_manager.library.import_review_preview import demo_plan
from game_archive_manager.library.import_review_view import ImportReviewPanel


def panel():
    widget = ImportReviewPanel()
    widget.set_plan(demo_plan())
    return widget


def test_table_has_all_proposals():
    widget = panel()
    assert widget.model.rowCount() == 4
    assert widget.model.columnCount() == 6
    widget.close()


def test_no_implicit_approvals_in_preview():
    widget = panel()
    assert widget.session.summary().unresolved == 4
    assert not hasattr(widget, "execute_import")
    widget.close()


def test_status_colors_preserve_import_and_pending():
    widget = panel()
    verified = widget.model.data(widget.model.index(0, 3), Qt.ItemDataRole.ForegroundRole)
    pending = widget.model.data(widget.model.index(1, 3), Qt.ItemDataRole.ForegroundRole)
    assert verified.name() != pending.name()
    widget.close()


def test_select_game_and_approve_explicitly():
    widget = panel()
    widget.table.selectRow(0)
    widget.approve_selected()
    assert widget.session.action_for(2) == "create_game"
    widget.close()


def test_risky_compilation_cannot_be_approved():
    widget = panel()
    widget.table.selectRow(2)
    assert not widget.approve_button.isEnabled()
    widget.skip_selected()
    assert widget.session.action_for(4) == "skip"
    widget.close()


def test_unknown_status_also_requires_review():
    widget = panel()
    widget.table.selectRow(3)
    assert not widget.approve_button.isEnabled()
    widget.close()


def test_search_filters_visible_rows_without_deleting_proposals():
    widget = panel()
    widget.search.setText("Puzzle")
    assert widget.filter.rowCount() == 1
    assert widget.session.summary().total == 4
    widget.close()


def test_reset_decision_restores_unreviewed_state():
    widget = panel()
    widget.table.selectRow(0)
    widget.skip_selected()
    widget.reset_selected()
    assert widget.session.action_for(2) is None
    widget.close()


def test_loading_another_plan_discards_stale_decisions():
    widget = panel()
    widget.table.selectRow(0)
    widget.skip_selected()
    widget.set_plan(demo_plan())
    assert widget.session.summary().unresolved == 4
    widget.close()


def test_browsed_spreadsheet_is_read_only(tmp_path):
    path = tmp_path / "checklist.csv"
    path.write_text('Game Title,Preferred Platform,Downloaded / Archived\nTest Game,PS2,Yes\n', encoding="utf-8")
    before = hashlib.sha256(path.read_bytes()).digest()
    widget = panel()
    widget.load_file(path)
    assert widget.session.summary().total == 1
    assert widget.session.plan.rows[0].archival_intent == "imported_verified"
    assert hashlib.sha256(path.read_bytes()).digest() == before
    widget.close()


def test_missing_console_requires_explicit_fallback(tmp_path):
    path = tmp_path / "no_platform.csv"
    path.write_text('Game Title,Downloaded / Archived\nTest Game,No\n', encoding="utf-8")
    widget = panel()
    try:
        widget.load_file(path)
    except ValueError as exc:
        assert "Missing platform column" in str(exc)
    else:
        raise AssertionError("Missing platform accepted without user's explicit choice")
    widget.load_file(path, platform_fallback="PSP")
    assert widget.session.plan.rows[0].platform == "PSP"
    widget.close()
