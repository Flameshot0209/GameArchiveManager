"""Read-only, scalable title-list filtering in the M26 review/editor UI.

All fixtures are synthetic SQLite databases; no production library, spreadsheet,
game archive or external media is opened.
"""
from __future__ import annotations

from hashlib import sha256

import pytest
from PySide6.QtWidgets import QApplication

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_view import TitleEditorPanel
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def _source(path):
    core = LibraryDatabase(path)
    core.initialize()
    first = core.create_game("Aster Valley", "PS2")
    core.add_version(first, "Wii", "Deluxe Edition")
    second = core.create_game("Other Quest", "GBA")
    third = core.create_game("Space Racer", "DS")
    return first, second, third


def _visible_titles(panel):
    return [
        panel.tree.topLevelItem(i).text(0)
        for i in range(panel.tree.topLevelItemCount())
        if not panel.tree.topLevelItem(i).isHidden()
    ]


def test_search_title_is_case_insensitive_and_clear_restores_list(qapp, tmp_path):
    source = tmp_path / "titles.sqlite3"
    _source(source)
    original = sha256(source.read_bytes()).hexdigest()
    panel = TitleEditorPanel(source, tmp_path / "unused-backups", development_mode=False)
    try:
        assert panel.title_search.objectName() == "titleEditorSearch"
        assert panel.search_status.text() == "Showing 3 of 3 games"
        panel.title_search.setText("   OTHER    QUEST ")
        assert len(_visible_titles(panel)) == 1
        assert "Other Quest" in _visible_titles(panel)[0]
        assert panel.search_status.text() == "Showing 1 of 3 games"
        panel.title_search.clear()
        assert len(_visible_titles(panel)) == 3
        assert panel.search_status.text() == "Showing 3 of 3 games"
        assert not panel.rename_button.isEnabled()
        assert not panel.alias_button.isEnabled()
        assert sha256(source.read_bytes()).hexdigest() == original
        assert not (tmp_path / "unused-backups").exists()
    finally:
        panel.close()


def test_search_matches_console_and_edition_without_changing_versions(qapp, tmp_path):
    source = tmp_path / "titles.sqlite3"
    _source(source)
    original = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "backups", development_mode=False)
    try:
        panel.title_search.setText("wii")
        assert len(_visible_titles(panel)) == 1
        assert "Aster Valley" in _visible_titles(panel)[0]
        assert panel.tree.topLevelItem(0).isExpanded()
        panel.title_search.setText("deluxe")
        assert len(_visible_titles(panel)) == 1
        assert "Aster Valley" in _visible_titles(panel)[0]
        panel.title_search.setText("GBA")
        assert len(_visible_titles(panel)) == 1
        assert "Other Quest" in _visible_titles(panel)[0]
        assert source.read_bytes() == original
    finally:
        panel.close()


def test_alias_search_refreshes_in_sandbox_without_touching_original(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    first, _, _ = _source(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    temp_root = editor.service.database_path.parent
    try:
        preview = editor.service.preview_alias(first, "Legacy Aster", platform="PS2")
        assert editor.service.add_source_alias(
            first, "Legacy Aster", platform="PS2",
            confirmed=True, expected_state=preview.state_token,
        ).changed
        editor.refresh()
        editor.title_search.setText("legacy aster")
        assert len(_visible_titles(editor)) == 1
        assert "Aster Valley" in _visible_titles(editor)[0]
        assert "Legacy Aster" in editor.tree.topLevelItem(0).toolTip(0)
        assert editor.search_status.text() == "Showing 1 of 3 games"
        assert source.read_bytes() == original
    finally:
        editor.close()
    assert source.read_bytes() == original
    assert not temp_root.exists()


def test_hidden_selection_cannot_be_used_as_edit_target(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    _source(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    try:
        assert editor._game_id() is not None
        assert editor.rename_button.isEnabled()
        editor.title_search.setText("no such game exists")
        assert _visible_titles(editor) == []
        assert editor.search_status.text() == "Showing 0 of 3 games"
        assert editor._game_id() is None
        assert not editor.rename_button.isEnabled()
        assert not editor.alias_button.isEnabled()
        editor.title_search.clear()
        assert len(_visible_titles(editor)) == 3
        assert source.read_bytes() == original
    finally:
        editor.close()


def test_refresh_keeps_filter_after_rename_without_old_name_alias(qapp, tmp_path):
    source = tmp_path / "original.sqlite3"
    first, _, _ = _source(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    try:
        editor.title_search.setText("aster valley")
        assert len(_visible_titles(editor)) == 1
        preview = editor.service.preview_rename(
            first, "Celestial Journey", remember_old_title=False
        )
        editor.service.rename_game(
            first, "Celestial Journey", confirmed=True,
            remember_old_title=False, expected_state=preview.state_token,
        )
        editor.refresh(selected_id=first)
        assert editor.title_search.text() == "aster valley"
        assert editor.search_status.text() == "Showing 0 of 3 games"
        assert editor._game_id() is None
        assert not editor.rename_button.isEnabled()
        editor.title_search.setText("celestial")
        assert len(_visible_titles(editor)) == 1
        assert "Celestial Journey" in _visible_titles(editor)[0]
        assert source.read_bytes() == original
    finally:
        editor.close()


def test_filtering_is_read_only_and_does_not_create_editor_tables(qapp, tmp_path):
    source = tmp_path / "external.sqlite3"
    _source(source)
    original = sha256(source.read_bytes()).hexdigest()
    panel = TitleEditorPanel(source, tmp_path / "backups", development_mode=False)
    try:
        for query in ("aster", "PS2", "deluxe", "space", "NOT FOUND", ""):
            panel.title_search.setText(query)
            assert not panel.rename_button.isEnabled()
            assert not panel.alias_button.isEnabled()
        assert sha256(source.read_bytes()).hexdigest() == original
        assert not (tmp_path / "backups").exists()
    finally:
        panel.close()
