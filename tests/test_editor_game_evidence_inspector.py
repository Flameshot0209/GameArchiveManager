"""Synthetic read-only logical game evidence and Title Review inspector tests.

No production database, game archive, original spreadsheet or external media.
"""
from __future__ import annotations

from hashlib import sha256

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QPlainTextEdit

from game_archive_manager.library.editor_demo import _demo_database
from game_archive_manager.library.editor_view import TitleEditorPanel
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel
from game_archive_manager.library.game_evidence import read_game_evidence


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def _source(path):
    _demo_database(path)
    return path


def _select_game(panel, gid):
    for index in range(panel.tree.topLevelItemCount()):
        item = panel.tree.topLevelItem(index)
        if item.data(0, Qt.ItemDataRole.UserRole) == gid:
            panel.tree.setCurrentItem(item)
            return item
    raise AssertionError("Expected game not found in synthetic library")


def test_read_game_details_shows_stable_ids_consoles_and_no_fake_verification(tmp_path):
    source = _source(tmp_path / "source.sqlite3")
    before = source.read_bytes()
    details = read_game_evidence(source, "demo_sonic")
    assert details.game_id == "demo_sonic"
    assert details.title == "Sonic Colors"
    assert {v.version_id for v in details.versions} == {"sonic_ds", "sonic_wii"}
    assert {v.platform for v in details.versions} == {"DS", "Wii"}
    assert details.aliases == ()
    content = details.as_text()
    assert "Stable game ID: demo_sonic" in content
    assert "sonic_ds" in content and "sonic_wii" in content
    assert "Accepted source-title aliases (0):" in content
    assert "does not establish physical ownership" in content
    assert source.read_bytes() == before


def test_missing_game_or_file_refuses_without_creating_anything(tmp_path):
    source = _source(tmp_path / "source.sqlite3")
    before = source.read_bytes()
    with pytest.raises(ValueError, match="no longer exists"):
        read_game_evidence(source, "missing-game")
    with pytest.raises(ValueError, match="valid logical game ID"):
        read_game_evidence(source, "")
    missing = tmp_path / "never-created.sqlite3"
    with pytest.raises(FileNotFoundError):
        read_game_evidence(missing, "demo_sonic")
    assert not missing.exists()
    assert source.read_bytes() == before


def test_readonly_inspector_button_shows_live_details_without_backups(qapp, tmp_path):
    source = _source(tmp_path / "source.sqlite3")
    before = sha256(source.read_bytes()).hexdigest()
    backups = tmp_path / "backups"
    panel = TitleEditorPanel(source, backups, development_mode=False)
    try:
        _select_game(panel, "demo_sonic")
        assert panel.inspect_game_button.objectName() == "inspectGameDetails"
        assert panel.inspect_game_button.isEnabled()
        assert not panel.rename_button.isEnabled()
        assert not panel.alias_button.isEnabled()
        panel.inspect_game_button.click()
        details = panel._game_details_dialog
        display = details.findChild(QPlainTextEdit, "gameDetailsText")
        assert display is not None and display.isReadOnly()
        assert details.isVisible()
        assert "Stable game ID: demo_sonic" in display.toPlainText()
        assert "version ID: sonic_wii" in display.toPlainText()
        assert sha256(source.read_bytes()).hexdigest() == before
        assert not backups.exists()
    finally:
        panel.close()


def test_hidden_title_disables_inspector_and_blocks_navigation(qapp, tmp_path):
    source = _source(tmp_path / "source.sqlite3")
    before = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "unused")
    try:
        _select_game(panel, "demo_sonic")
        panel.title_search.setText("persona")
        assert panel._game_id() is None
        assert not panel.inspect_game_button.isEnabled()
        assert panel._inspect_selected_game() is False
        assert panel._game_details_dialog is None
        assert source.read_bytes() == before
    finally:
        panel.close()


def test_reopening_dialog_refreshes_selected_game_not_previous_game(qapp, tmp_path):
    source = _source(tmp_path / "source.sqlite3")
    before = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "unused")
    try:
        _select_game(panel, "demo_sonic")
        assert panel._inspect_selected_game()
        assert "demo_sonic" in panel._game_details_text.toPlainText()
        _select_game(panel, "demo_persona")
        assert panel._inspect_selected_game()
        current = panel._game_details_text.toPlainText()
        assert "Stable game ID: demo_persona" in current
        assert "Stable game ID: demo_sonic" not in current
        assert source.read_bytes() == before
    finally:
        panel.close()


def test_disposable_alias_is_visible_only_in_temporary_inspector(qapp, tmp_path):
    source = _source(tmp_path / "original.sqlite3")
    original = source.read_bytes()
    panel = DisposableTitleEditorPanel(source)
    temporary_root = panel.service.database_path.parent
    try:
        preview = panel.service.preview_alias(
            "demo_sonic", "Alternate Sonic Label", platform="DS"
        )
        result = panel.service.add_source_alias(
            "demo_sonic", "Alternate Sonic Label", platform="DS",
            confirmed=True, expected_state=preview.state_token
        )
        assert result.changed
        panel.refresh(selected_id="demo_sonic")
        assert panel._inspect_selected_game()
        details = panel._game_details_text.toPlainText()
        assert "Alternate Sonic Label [DS]" in details
        assert "Stable game ID: demo_sonic" in details
        assert read_game_evidence(source, "demo_sonic").aliases == ()
        assert source.read_bytes() == original
    finally:
        panel.close()
    assert not temporary_root.exists()
    assert source.read_bytes() == original


def test_disposable_rename_updates_inspector_without_changing_source(qapp, tmp_path):
    source = _source(tmp_path / "original.sqlite3")
    before = source.read_bytes()
    panel = DisposableTitleEditorPanel(source)
    try:
        _select_game(panel, "demo_sonic")
        assert panel._inspect_selected_game()
        assert "Title: Sonic Colors" in panel._game_details_text.toPlainText()
        preview = panel.service.preview_rename(
            "demo_sonic", "Sonic Colors [TEST]", remember_old_title=True
        )
        assert panel.service.rename_game(
            "demo_sonic", "Sonic Colors [TEST]",
            remember_old_title=True, confirmed=True,
            expected_state=preview.state_token,
        ).changed
        panel.refresh(selected_id="demo_sonic")
        assert panel._inspect_selected_game()
        text = panel._game_details_text.toPlainText()
        assert "Title: Sonic Colors [TEST]" in text
        assert "Sonic Colors [all consoles]" in text
        assert "version ID: sonic_ds" in text
        assert source.read_bytes() == before
    finally:
        panel.close()
    assert source.read_bytes() == before


def test_readonly_inspector_never_initializes_optional_editor_schema(qapp, tmp_path):
    source = _source(tmp_path / "source.sqlite3")
    before = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "unused-backups")
    try:
        for gid in ("demo_sonic", "demo_persona", "demo_zelda"):
            _select_game(panel, gid)
            assert panel._inspect_selected_game()
            assert "Stable game ID: " + gid in panel._game_details_text.toPlainText()
        assert source.read_bytes() == before
        assert not (tmp_path / "unused-backups").exists()
    finally:
        panel.close()
