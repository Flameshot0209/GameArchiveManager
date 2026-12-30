"""Read-only paired game comparison for current reconciliation recommendations.

All tests use synthetic temporary SQLite. No ROMs, real library, spreadsheets,
actual file scans, exports, or production editing.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox, QPlainTextEdit
import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_demo import _demo_database
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel
from game_archive_manager.library.editor_view import TitleEditorPanel
from game_archive_manager.library.game_evidence import read_game_evidence_pair


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def _library(path):
    _demo_database(path)
    other = LibraryDatabase(path).create_game("Sonic Colours", "DS")
    return other


def _pair(panel, other):
    for i in range(panel.recommendations.topLevelItemCount()):
        item = panel.recommendations.topLevelItem(i)
        entry = item.data(0, Qt.ItemDataRole.UserRole)
        if entry is not None and set(entry.game_ids) == {"demo_sonic", other}:
            return item
    raise AssertionError("Expected a synthetic Sonic title recommendation")


def _defer(panel, other):
    entry = _pair(panel, other).data(0, Qt.ItemDataRole.UserRole)
    preview = panel.service.preview_review_later(
        entry.game_ids, entry.kind, entry.evidence_signature,
        reason="Check original packaging",
    )
    assert panel.service.review_later(
        entry.game_ids, entry.kind, entry.evidence_signature,
        reason="Check original packaging", confirmed=True,
        expected_state=preview.state_token,
    ).changed


def test_pair_reader_returns_two_separate_game_ids_in_requested_order(tmp_path):
    source = tmp_path / "library.sqlite3"
    other = _library(source)
    before = source.read_bytes()
    first, second = read_game_evidence_pair(source, (other, "demo_sonic"))
    assert first.game_id == other
    assert first.title == "Sonic Colours"
    assert {v.platform for v in first.versions} == {"DS"}
    assert second.game_id == "demo_sonic"
    assert second.title == "Sonic Colors"
    assert {v.version_id for v in second.versions} == {"sonic_ds", "sonic_wii"}
    assert first.game_id != second.game_id
    assert source.read_bytes() == before


def test_pair_reader_refuses_duplicate_or_missing_game_without_writes(tmp_path):
    source = tmp_path / "library.sqlite3"
    other = _library(source)
    before = source.read_bytes()
    for ids in (("demo_sonic",), ("demo_sonic", "demo_sonic"),
                ("demo_sonic", ""), ("demo_sonic", 2)):
        with pytest.raises(ValueError, match="two distinct logical game"):
            read_game_evidence_pair(source, ids)
    with pytest.raises(ValueError, match="no longer exists"):
        read_game_evidence_pair(source, ("demo_sonic", "no-such-game"))
    nonexistent = tmp_path / "absent.sqlite3"
    with pytest.raises(FileNotFoundError):
        read_game_evidence_pair(nonexistent, ("demo_sonic", other))
    assert not nonexistent.exists()
    assert source.read_bytes() == before


def test_readonly_compare_button_opens_two_noneditable_columns(qapp, tmp_path):
    source = tmp_path / "library.sqlite3"
    other = _library(source)
    before = source.read_bytes()
    backups = tmp_path / "backups"
    panel = TitleEditorPanel(source, backups, development_mode=False)
    try:
        panel.tabs.setCurrentIndex(1)
        panel.recommendations.setCurrentItem(_pair(panel, other))
        assert panel.compare_games_button.objectName() == "compareRecommendationGames"
        assert panel.compare_games_button.text() == "Compare Both Games..."
        assert panel.compare_games_button.isEnabled()
        assert not panel.recommendation_rename.isEnabled()
        panel.title_search.setText("persona")
        panel.compare_games_button.click()
        assert panel.tabs.currentIndex() == 1
        assert panel.title_search.text() == "persona"
        dlg = panel._compare_games_dialog
        assert dlg.isVisible()
        a = dlg.findChild(QPlainTextEdit, "comparisonGameA")
        b = dlg.findChild(QPlainTextEdit, "comparisonGameB")
        assert a is not None and b is not None
        assert a.isReadOnly() and b.isReadOnly()
        combined = a.toPlainText() + "\n" + b.toPlainText()
        assert "Stable game ID: demo_sonic" in combined
        assert "Stable game ID: " + other in combined
        assert "version ID: sonic_ds" in combined
        assert "version ID: sonic_wii" in combined
        assert source.read_bytes() == before
        assert not backups.exists()
    finally:
        panel.close()


def test_repeat_compare_reuses_dialog_without_changing_titles(qapp, tmp_path):
    source = tmp_path / "library.sqlite3"
    other = _library(source)
    before = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "unused", development_mode=False)
    try:
        panel.recommendations.setCurrentItem(_pair(panel, other))
        assert panel._compare_recommendation_games() is True
        dialog = panel._compare_games_dialog
        assert panel._compare_recommendation_games() is True
        assert panel._compare_games_dialog is dialog
        assert len(panel._compare_games_texts) == 2
        assert source.read_bytes() == before
    finally:
        panel.close()


def test_filtering_recommendation_disables_comparison(qapp, tmp_path):
    source = tmp_path / "library.sqlite3"
    other = _library(source)
    before = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "unused")
    try:
        panel.tabs.setCurrentIndex(1)
        panel.recommendations.setCurrentItem(_pair(panel, other))
        assert panel.compare_games_button.isEnabled()
        panel.recommendation_search.setText("nothing can match this recommendation")
        assert not panel.compare_games_button.isEnabled()
        assert panel._compare_recommendation_games() is False
        assert panel._compare_games_dialog is None
        assert source.read_bytes() == before
    finally:
        panel.close()


def test_stale_recommendation_refuses_comparison(qapp, tmp_path, monkeypatch):
    source = tmp_path / "library.sqlite3"
    other = _library(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    try:
        editor.tabs.setCurrentIndex(1)
        editor.recommendations.setCurrentItem(_pair(editor, other))
        monkeypatch.setattr(
            QMessageBox, "warning",
            lambda *args, **kwargs: QMessageBox.StandardButton.Ok,
        )
        preview = editor.service.preview_rename(
            "demo_sonic", "A Distinct Unrelated Game", remember_old_title=False
        )
        assert editor.service.rename_game(
            "demo_sonic", "A Distinct Unrelated Game",
            remember_old_title=False, confirmed=True,
            expected_state=preview.state_token,
        ).changed
        assert editor._compare_recommendation_games() is False
        assert editor._compare_games_dialog is None
        assert editor.tabs.currentIndex() == 1
        assert source.read_bytes() == original
    finally:
        editor.close()


def test_historical_deferred_evidence_never_enables_comparison(qapp, tmp_path):
    source = tmp_path / "library.sqlite3"
    other = _library(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    try:
        _defer(editor, other)
        preview = editor.service.preview_rename(
            "demo_sonic", "An Unrelated Title", remember_old_title=False
        )
        assert editor.service.rename_game(
            "demo_sonic", "An Unrelated Title",
            remember_old_title=False, confirmed=True,
            expected_state=preview.state_token,
        ).changed
        editor.refresh()
        historical = next(
            editor.recommendations.topLevelItem(i)
            for i in range(editor.recommendations.topLevelItemCount())
            if editor.recommendations.topLevelItem(i).data(
                0, Qt.ItemDataRole.UserRole + 1
            ) is not None
        )
        editor.recommendations.setCurrentItem(historical)
        assert not editor.compare_games_button.isEnabled()
        assert editor._compare_recommendation_games() is False
        assert editor._compare_games_dialog is None
        assert source.read_bytes() == original
    finally:
        editor.close()


def test_disposable_scoped_alias_visible_on_only_its_owner_side(qapp, tmp_path):
    source = tmp_path / "library.sqlite3"
    other = _library(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    root = editor.service.database_path.parent
    try:
        preview = editor.service.preview_alias(
            "demo_sonic", "Custom Sonic Origin", platform="DS",
        )
        assert editor.service.add_source_alias(
            "demo_sonic", "Custom Sonic Origin", platform="DS",
            confirmed=True, expected_state=preview.state_token,
        ).changed
        editor.refresh()
        editor.recommendations.setCurrentItem(_pair(editor, other))
        assert editor._compare_recommendation_games() is True
        paragraphs = [
            value.toPlainText() for value in editor._compare_games_texts
        ]
        owner_side = next(text for text in paragraphs if
                          "Stable game ID: demo_sonic" in text)
        separate_side = next(text for text in paragraphs if
                             f"Stable game ID: {other}" in text)
        assert "Custom Sonic Origin [DS]" in owner_side
        assert "Custom Sonic Origin" not in separate_side
        assert source.read_bytes() == original
    finally:
        editor.close()
    assert not root.exists()
    assert source.read_bytes() == original


def test_no_recommendation_has_no_comparison_action(qapp, tmp_path):
    source = tmp_path / "one.sqlite3"
    db = LibraryDatabase(source)
    db.initialize()
    db.create_game("Unrelated Adventure", "GBA")
    before = source.read_bytes()
    panel = TitleEditorPanel(source, tmp_path / "backups")
    try:
        assert panel.recommendations.topLevelItemCount() == 0
        assert not panel.compare_games_button.isEnabled()
        assert panel._compare_recommendation_games() is False
        assert panel._compare_games_dialog is None
        assert source.read_bytes() == before
    finally:
        panel.close()
