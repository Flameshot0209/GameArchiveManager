"""Inspect recommendation targets read-only without switching to Edit Titles.

Tests use only disposable synthetic SQLite and temporary PySide6 widgets.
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
    return LibraryDatabase(path).create_game("Sonic Colours", "DS")


def _pair(panel, other):
    for index in range(panel.recommendations.topLevelItemCount()):
        item = panel.recommendations.topLevelItem(index)
        entry = item.data(0, Qt.ItemDataRole.UserRole)
        if entry is not None and set(entry.game_ids) == {"demo_sonic", other}:
            return item
    raise AssertionError("Expected synthetic two-game title recommendation")


def _target(panel, gid):
    for index in range(panel.recommendation_target.count()):
        if panel.recommendation_target.itemData(index) == gid:
            panel.recommendation_target.setCurrentIndex(index)
            return
    raise AssertionError("Recommendation game not in target dropdown")


def _defer(editor, other):
    entry = _pair(editor, other).data(0, Qt.ItemDataRole.UserRole)
    preview = editor.service.preview_review_later(
        entry.game_ids, entry.kind, entry.evidence_signature,
        reason="Compare physical title later",
    )
    assert editor.service.review_later(
        entry.game_ids, entry.kind, entry.evidence_signature,
        reason="Compare physical title later", confirmed=True,
        expected_state=preview.state_token,
    ).changed


def test_readonly_recommendation_inspection_does_not_change_title_tree_or_source(
    qapp, tmp_path
):
    source = tmp_path / "original.sqlite3"
    other = _library(source)
    before = source.read_bytes()
    backups = tmp_path / "backups"
    panel = TitleEditorPanel(source, backups, development_mode=False)
    try:
        panel.tabs.setCurrentIndex(1)
        panel.recommendations.setCurrentItem(_pair(panel, other))
        _target(panel, other)
        panel.title_search.setText("persona")
        assert panel.inspect_recommendation_button.objectName() == (
            "inspectRecommendationTarget"
        )
        assert panel.inspect_recommendation_button.isEnabled()
        assert not panel.recommendation_rename.isEnabled()
        panel.inspect_recommendation_button.click()
        assert panel.tabs.currentIndex() == 1
        assert panel.title_search.text() == "persona"
        assert panel._game_details_dialog.isVisible()
        text = panel._game_details_text.toPlainText()
        assert f"Stable game ID: {other}" in text
        assert "Title: Sonic Colours" in text
        assert "Accepted source-title aliases (0):" in text
        assert source.read_bytes() == before
        assert not backups.exists()
    finally:
        panel.close()


def test_switch_target_updates_existing_inspector_window(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    other = _library(source)
    before = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "backups")
    try:
        panel.tabs.setCurrentIndex(1)
        panel.recommendations.setCurrentItem(_pair(panel, other))
        _target(panel, other)
        assert panel._inspect_recommendation_target() is True
        dialog = panel._game_details_dialog
        assert f"Stable game ID: {other}" in panel._game_details_text.toPlainText()
        _target(panel, "demo_sonic")
        assert panel._inspect_recommendation_target() is True
        assert panel._game_details_dialog is dialog
        text = panel._game_details_text.toPlainText()
        assert "Stable game ID: demo_sonic" in text
        assert f"Stable game ID: {other}" not in text
        assert "version ID: sonic_ds" in text
        assert "version ID: sonic_wii" in text
        assert panel.tabs.currentIndex() == 1
        assert source.read_bytes() == before
    finally:
        panel.close()


def test_hidden_recommendation_cannot_open_inspector(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    other = _library(source)
    before = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "backups")
    try:
        panel.tabs.setCurrentIndex(1)
        panel.recommendations.setCurrentItem(_pair(panel, other))
        assert panel.inspect_recommendation_button.isEnabled()
        panel.recommendation_search.setText("this definitely cannot match")
        assert not panel.inspect_recommendation_button.isEnabled()
        assert panel._inspect_recommendation_target() is False
        assert panel._game_details_dialog is None
        assert source.read_bytes() == before
    finally:
        panel.close()


def test_historical_review_later_is_never_current_inspection(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    other = _library(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    try:
        _defer(editor, other)
        preview = editor.service.preview_rename(
            "demo_sonic", "An Unrelated Different Title",
            remember_old_title=False,
        )
        assert editor.service.rename_game(
            "demo_sonic", "An Unrelated Different Title",
            remember_old_title=False,
            confirmed=True, expected_state=preview.state_token,
        ).changed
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
        assert not editor.inspect_recommendation_button.isEnabled()
        assert editor._inspect_recommendation_target() is False
        assert editor._game_details_dialog is None
        assert editor.tabs.currentIndex() == 1
        assert source.read_bytes() == original
    finally:
        editor.close()


def test_stale_recommendation_cannot_inspect_changed_evidence(
    qapp, tmp_path, monkeypatch
):
    source = tmp_path / "original.sqlite3"
    other = _library(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    try:
        editor.tabs.setCurrentIndex(1)
        editor.recommendations.setCurrentItem(_pair(editor, other))
        _target(editor, "demo_sonic")
        assert editor.inspect_recommendation_button.isEnabled()
        monkeypatch.setattr(
            QMessageBox, "warning",
            lambda *args, **kwargs: QMessageBox.StandardButton.Ok,
        )
        preview = editor.service.preview_rename(
            "demo_sonic", "A Third Completely Different Game",
            remember_old_title=False,
        )
        assert editor.service.rename_game(
            "demo_sonic", "A Third Completely Different Game",
            remember_old_title=False, confirmed=True,
            expected_state=preview.state_token,
        ).changed
        assert editor._inspect_recommendation_target() is False
        assert editor._game_details_dialog is None
        assert editor.tabs.currentIndex() == 1
        assert source.read_bytes() == original
    finally:
        editor.close()


def test_disposable_alias_is_visible_but_original_source_is_unmodified(
    qapp, tmp_path
):
    source = tmp_path / "original.sqlite3"
    other = _library(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    root = editor.service.database_path.parent
    try:
        preview = editor.service.preview_alias(
            "demo_sonic", "Sonic Alternate Source Title", platform="DS",
        )
        assert editor.service.add_source_alias(
            "demo_sonic", "Sonic Alternate Source Title",
            platform="DS", confirmed=True,
            expected_state=preview.state_token,
        ).changed
        editor.refresh()
        editor.tabs.setCurrentIndex(1)
        editor.recommendations.setCurrentItem(_pair(editor, other))
        _target(editor, "demo_sonic")
        assert editor._inspect_recommendation_target() is True
        assert "Sonic Alternate Source Title [DS]" in (
            editor._game_details_text.toPlainText()
        )
        assert source.read_bytes() == original
    finally:
        editor.close()
    assert not root.exists()
    assert source.read_bytes() == original


def test_no_recommendations_no_direct_inspection(qapp, tmp_path):
    source = tmp_path / "one_game.sqlite3"
    db = LibraryDatabase(source)
    db.initialize()
    db.create_game("Unrelated Adventure", "GBA")
    before = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "backups")
    try:
        assert panel.recommendations.topLevelItemCount() == 0
        assert not panel.inspect_recommendation_button.isEnabled()
        assert panel._inspect_recommendation_target() is False
        assert panel._game_details_dialog is None
        assert source.read_bytes() == before
    finally:
        panel.close()
