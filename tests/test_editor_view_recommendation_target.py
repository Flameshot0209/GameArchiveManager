"""Read-only 'View Target Game' navigation from reconciliation recommendations.

All databases are synthetic and temporary. No real archive or Master source is
opened, and viewing must not grant write permission to connected libraries.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox
import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_demo import _demo_database
from game_archive_manager.library.editor_view import TitleEditorPanel
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def _library(path):
    _demo_database(path)
    other = LibraryDatabase(path).create_game("Sonic Colours", "DS")
    return other


def _pair(panel, other):
    for index in range(panel.recommendations.topLevelItemCount()):
        item = panel.recommendations.topLevelItem(index)
        entry = item.data(0, Qt.ItemDataRole.UserRole)
        if entry is not None and set(entry.game_ids) == {"demo_sonic", other}:
            return item
    raise AssertionError("Synthetic recommendation missing")


def _choose_target(panel, gid):
    for index in range(panel.recommendation_target.count()):
        if panel.recommendation_target.itemData(index) == gid:
            panel.recommendation_target.setCurrentIndex(index)
            return
    raise AssertionError("Requested game not in selected recommendation")


def _select_game_row(panel, gid):
    for index in range(panel.tree.topLevelItemCount()):
        row = panel.tree.topLevelItem(index)
        if row.data(0, Qt.ItemDataRole.UserRole) == gid:
            panel.tree.setCurrentItem(row)
            return
    raise AssertionError("Logical game missing from title tree")


def _defer(panel, other):
    entry = _pair(panel, other).data(0, Qt.ItemDataRole.UserRole)
    preview = panel.service.preview_review_later(
        entry.game_ids, entry.kind, entry.evidence_signature,
        reason="Review physical title later",
    )
    assert panel.service.review_later(
        entry.game_ids, entry.kind, entry.evidence_signature,
        confirmed=True, expected_state=preview.state_token,
        reason="Review physical title later",
    ).changed


def test_readonly_review_can_view_target_without_writes(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    other = _library(source)
    before = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "backups", development_mode=False)
    try:
        panel.tabs.setCurrentIndex(1)
        panel.recommendations.setCurrentItem(_pair(panel, other))
        _choose_target(panel, other)
        assert panel.view_target_button.objectName() == "viewRecommendationTarget"
        assert panel.view_target_button.text() == "View Target Game"
        assert panel.view_target_button.isEnabled()
        assert not panel.recommendation_rename.isEnabled()
        _select_game_row(panel, other)
        panel.title_search.setText("persona")
        assert panel._game_id() is None
        panel.view_target_button.click()
        assert panel.tabs.currentIndex() == 0
        assert panel.title_search.text() == ""
        assert panel._game_id() == other
        assert "No edit or decision was made" in panel.status.text()
        assert not panel.rename_button.isEnabled()
        assert not panel.alias_button.isEnabled()
        assert source.read_bytes() == before
        assert not (tmp_path / "backups").exists()
    finally:
        panel.close()


def test_disposable_sandbox_navigation_keeps_source_and_temp_cleanup(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    other = _library(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    root = editor.service.database_path.parent
    working = editor.service.database_path.read_bytes()
    try:
        editor.tabs.setCurrentIndex(1)
        editor.recommendations.setCurrentItem(_pair(editor, other))
        _choose_target(editor, "demo_sonic")
        editor.title_search.setText("persona")
        assert editor._view_recommendation_target() is True
        assert editor._game_id() == "demo_sonic"
        assert editor.tabs.currentIndex() == 0
        assert editor.rename_button.isEnabled()  # only the disposable copy
        assert editor.service.database_path.read_bytes() == working
        assert source.read_bytes() == original
        assert not editor.service.backup_path.exists()
    finally:
        editor.close()
    assert not root.exists()
    assert source.read_bytes() == original


def test_filtered_out_recommendation_cannot_navigate(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    other = _library(source)
    original = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "backups")
    try:
        panel.tabs.setCurrentIndex(1)
        panel.recommendations.setCurrentItem(_pair(panel, other))
        assert panel.view_target_button.isEnabled()
        panel.recommendation_search.setText("NOT A REAL RECOMMENDATION")
        assert not panel.view_target_button.isEnabled()
        assert panel._view_recommendation_target() is False
        assert panel.tabs.currentIndex() == 1
        assert source.read_bytes() == original
    finally:
        panel.close()


def test_historical_deferred_evidence_is_not_navigable(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    other = _library(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    try:
        _defer(editor, other)
        editor.service.rename_game(
            "demo_sonic", "A Completely Different Story",
            remember_old_title=False,
            confirmed=True,
            expected_state=editor.service.preview_rename(
                "demo_sonic", "A Completely Different Story",
                remember_old_title=False,
            ).state_token,
        )
        editor.refresh()
        historical = next(
            editor.recommendations.topLevelItem(i)
            for i in range(editor.recommendations.topLevelItemCount())
            if editor.recommendations.topLevelItem(i).data(
                0, Qt.ItemDataRole.UserRole + 1
            ) is not None
        )
        editor.tabs.setCurrentIndex(1)
        editor.recommendations.setCurrentItem(historical)
        assert not editor.view_target_button.isEnabled()
        assert editor._view_recommendation_target() is False
        assert editor.tabs.currentIndex() == 1
        assert source.read_bytes() == original
    finally:
        editor.close()


def test_stale_recommendation_cannot_navigate_old_evidence(
    qapp, tmp_path, monkeypatch
):
    source = tmp_path / "original.sqlite3"
    other = _library(source)
    before = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    try:
        editor.tabs.setCurrentIndex(1)
        editor.recommendations.setCurrentItem(_pair(editor, other))
        _choose_target(editor, other)
        _select_game_row(editor, other)
        editor.title_search.setText("persona")
        assert editor.view_target_button.isEnabled()
        monkeypatch.setattr(
            QMessageBox, "warning", lambda *args, **kwargs:
            QMessageBox.StandardButton.Ok
        )
        # Renaming a game in the disposable copy invalidates the displayed
        # recommendation evidence; old UI evidence cannot be trusted.
        previous = editor.service.preview_rename(
            "demo_sonic", "A Distinct Updated Title",
            remember_old_title=False,
        )
        editor.service.rename_game(
            "demo_sonic", "A Distinct Updated Title",
            remember_old_title=False, confirmed=True,
            expected_state=previous.state_token,
        )
        assert editor._view_recommendation_target() is False
        assert editor.tabs.currentIndex() == 1
        assert editor.title_search.text() == "persona"
        assert editor._game_id() is None
        assert source.read_bytes() == before
    finally:
        editor.close()


def test_no_recommendation_has_no_view_target(qapp, tmp_path):
    source = tmp_path / "single.sqlite3"
    db = LibraryDatabase(source)
    db.initialize()
    db.create_game("Unrelated Adventure", "GBA")
    original = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "backups")
    try:
        assert panel.recommendations.topLevelItemCount() == 0
        assert not panel.view_target_button.isEnabled()
        assert panel._view_recommendation_target() is False
        assert source.read_bytes() == original
    finally:
        panel.close()
