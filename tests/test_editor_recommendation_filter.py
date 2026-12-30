"""Read-only Recommendations filtering, visibility guards and disposable history.

Synthetic SQLite only: no original library, game archive, spreadsheet or media.
"""
from __future__ import annotations

from contextlib import closing
import sqlite3

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_demo import _demo_database
from game_archive_manager.library.editor_view import TitleEditorPanel
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def _source(path):
    _demo_database(path)
    other = LibraryDatabase(path).create_game("Sonic Colours", "DS")
    return other


def _visible(panel):
    return [
        panel.recommendations.topLevelItem(i)
        for i in range(panel.recommendations.topLevelItemCount())
        if not panel.recommendations.topLevelItem(i).isHidden()
    ]


def _pair_item(panel, other):
    for i in range(panel.recommendations.topLevelItemCount()):
        item = panel.recommendations.topLevelItem(i)
        entry = item.data(0, Qt.ItemDataRole.UserRole)
        if entry is not None and set(entry.game_ids) == {"demo_sonic", other}:
            return item
    raise AssertionError("Expected synthetic Sonic Colors / Sonic Colours recommendation")


def _defer(editor, other, reason):
    entry = _pair_item(editor, other).data(0, Qt.ItemDataRole.UserRole)
    preview = editor.service.preview_review_later(
        entry.game_ids, entry.kind, entry.evidence_signature, reason=reason
    )
    result = editor.service.review_later(
        entry.game_ids, entry.kind, entry.evidence_signature,
        reason=reason, confirmed=True, expected_state=preview.state_token
    )
    assert result.changed


def test_readonly_search_text_state_and_clear_do_not_write(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    other = _source(source)
    original = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "uncreated-backups")
    try:
        expected = _pair_item(panel, other)
        total = panel.recommendations.topLevelItemCount()
        assert panel.recommendation_search.objectName() == "recommendationSearch"
        assert panel.recommendation_state_filter.objectName() == "recommendationStateFilter"
        assert panel.recommendation_count.text() == f"Showing {total} of {total} recommendations"
        panel.recommendation_search.setText("  SoNiC   COLOURS ")
        assert expected in _visible(panel)
        assert panel.recommendation_count.text() == f"Showing 1 of {total} recommendations"
        panel.recommendation_state_filter.setCurrentText("Review Later")
        assert not _visible(panel)
        panel.recommendation_state_filter.setCurrentText("To Review")
        assert expected in _visible(panel)
        panel.recommendation_search.clear()
        panel.recommendation_state_filter.setCurrentIndex(0)
        assert len(_visible(panel)) == total
        assert source.read_bytes() == original
        assert not (tmp_path / "uncreated-backups").exists()
    finally:
        panel.close()


def test_search_matches_kind_and_console_and_preserves_filter_on_refresh(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    other = _source(source)
    original = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "backups")
    try:
        pair = _pair_item(panel, other)
        kind = pair.data(0, Qt.ItemDataRole.UserRole).kind
        panel.recommendation_search.setText(kind.upper())
        assert pair in _visible(panel)
        panel.recommendation_search.setText("DS")
        assert pair in _visible(panel)
        panel.recommendation_state_filter.setCurrentText("To Review")
        panel._refresh_recommendations()
        assert panel.recommendation_search.text() == "DS"
        assert panel.recommendation_state_filter.currentText() == "To Review"
        assert any("Sonic" in item.text(0) for item in _visible(panel))
        assert source.read_bytes() == original
    finally:
        panel.close()


def test_hidden_recommendation_cannot_authorize_sandbox_edits(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    other = _source(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    try:
        editor.recommendations.setCurrentItem(_pair_item(editor, other))
        assert editor._recommendation() is not None
        assert editor.recommendation_rename.isEnabled()
        editor.recommendation_search.setText("NO MATCHING RECOMMENDATION")
        assert editor._recommendation() is None
        assert not editor.recommendation_rename.isEnabled()
        assert not editor.recommendation_alias.isEnabled()
        assert not editor.keep_separate_button.isEnabled()
        assert not editor.review_later_button.isEnabled()
        working = editor.service.database_path.read_bytes()
        editor._keep_separate()
        editor._review_later()
        assert editor.service.database_path.read_bytes() == working
        assert source.read_bytes() == original
    finally:
        editor.close()


def test_active_recommendation_becomes_filterable_review_later(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    other = _source(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    root = editor.service.database_path.parent
    try:
        _defer(editor, other, "Compare physical box title")
        editor.refresh()
        editor.recommendation_state_filter.setCurrentText("Review Later")
        assert len(_visible(editor)) == 1
        assert "Sonic" in _visible(editor)[0].text(0)
        editor.recommendation_search.setText("PHYSICAL BOX")
        assert len(_visible(editor)) == 1
        editor.recommendation_state_filter.setCurrentText("To Review")
        assert not _visible(editor)
        assert source.read_bytes() == original
    finally:
        editor.close()
    assert not root.exists()


def test_historical_deferred_evidence_filters_but_has_no_edit_actions(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    other = _source(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    try:
        _defer(editor, other, "Old comparison reason")
        with closing(sqlite3.connect(editor.service.database_path)) as db:
            db.execute(
                "UPDATE games SET title=? WHERE id=?",
                ("Completely Different Sonic Name", "demo_sonic"),
            )
            db.commit()
        editor.refresh()
        editor.recommendation_state_filter.setCurrentText(
            "Saved Review Later — evidence changed"
        )
        historical = _visible(editor)
        assert len(historical) == 1
        editor.recommendation_search.setText("OLD COMPARISON REASON")
        assert historical == _visible(editor)
        editor.recommendations.setCurrentItem(historical[0])
        assert "historical evidence" in editor.recommendation_details.text()
        assert editor._recommendation() is None
        assert not editor.keep_separate_button.isEnabled()
        assert not editor.review_later_button.isEnabled()
        assert not editor.recommendation_rename.isEnabled()
        assert not editor.recommendation_alias.isEnabled()
        assert source.read_bytes() == original
    finally:
        editor.close()


def test_recommendation_preparation_reveals_title_hidden_by_other_search(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    other = _source(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    try:
        editor.title_search.setText("persona")
        editor.recommendations.setCurrentItem(_pair_item(editor, other))
        editor._prepare_recommended_edit(False)
        assert editor.tabs.currentIndex() == 0
        assert editor.title_search.text() == ""
        assert editor._game_id() in {"demo_sonic", other}
        assert editor.rename_button.isEnabled()
        assert "No change has been made" in editor.status.text()
        assert source.read_bytes() == original
    finally:
        editor.close()


def test_no_recommendations_remains_safe_when_filters_change(qapp, tmp_path):
    source = tmp_path / "lonely.sqlite3"
    db = LibraryDatabase(source)
    db.initialize()
    db.create_game("Unrelated Adventure", "PS2")
    original = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "backups")
    try:
        panel.recommendation_search.setText("anything")
        panel.recommendation_state_filter.setCurrentText("Review Later")
        panel._refresh_recommendations()
        assert panel.recommendations.topLevelItemCount() == 0
        assert panel.recommendation_count.text() == "Showing 0 of 0 recommendations"
        assert not panel.keep_separate_button.isEnabled()
        assert not panel.review_later_button.isEnabled()
        assert source.read_bytes() == original
    finally:
        panel.close()
