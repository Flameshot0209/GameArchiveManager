"""Read-only metadata difference summaries for two separate logical games.

Uses only transient synthetic SQLite. The summary is *not* a game identity,
merge, ownership, or file verification decision.
"""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox, QPlainTextEdit
import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_demo import _demo_database
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel
from game_archive_manager.library.editor_view import TitleEditorPanel
from game_archive_manager.library.game_evidence import (
    GameEvidence, GameVersionEvidence, read_game_evidence_pair,
    describe_game_differences,
)


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def _source(path):
    _demo_database(path)
    return LibraryDatabase(path).create_game("Sonic Colours", "DS")


def _pair(editor, other):
    for index in range(editor.recommendations.topLevelItemCount()):
        row = editor.recommendations.topLevelItem(index)
        rec = row.data(0, Qt.ItemDataRole.UserRole)
        if rec is not None and set(rec.game_ids) == {"demo_sonic", other}:
            return row
    raise AssertionError("Expected two-game synthetic Sonic recommendation")


def _defer(editor, other):
    entry = _pair(editor, other).data(0, Qt.ItemDataRole.UserRole)
    preview = editor.service.preview_review_later(
        entry.game_ids, entry.kind, entry.evidence_signature,
        reason="Inspect original packaging later",
    )
    assert editor.service.review_later(
        entry.game_ids, entry.kind, entry.evidence_signature,
        reason="Inspect original packaging later",
        confirmed=True, expected_state=preview.state_token,
    ).changed


def test_summary_labels_actual_console_overlap_and_differences(tmp_path):
    source = tmp_path / "demo.sqlite3"
    other = _source(source)
    original = source.read_bytes()
    a, b = read_game_evidence_pair(source, (other, "demo_sonic"))
    summary = describe_game_differences(a, b)
    assert "NOT A MERGE RECOMMENDATION" in summary
    assert "Title spellings: different" in summary
    assert "Console versions recorded: Game A 1; Game B 2" in summary
    assert "Shared console labels: DS" in summary
    assert "Only Game A console labels: none" in summary
    assert "Only Game B console labels: Wii" in summary
    assert "Accepted source-title aliases: Game A 0; Game B 0" in summary
    assert "No game identity, ownership, integrity or merge decision is inferred" in summary
    assert source.read_bytes() == original


def test_same_normalized_spelling_does_not_imply_same_identity():
    a = GameEvidence(
        "game_a", " Same   Title ",
        (GameVersionEvidence("v1", "GBA", ""),), ()
    )
    b = GameEvidence(
        "game_b", "same title",
        (GameVersionEvidence("v2", "DS", ""),), ()
    )
    summary = describe_game_differences(a, b)
    assert "Title spellings: same after case/whitespace normalization" in summary
    assert "Shared console labels: none" in summary
    assert "Only Game A console labels: GBA" in summary
    assert "Only Game B console labels: DS" in summary
    assert "NOT A MERGE RECOMMENDATION" in summary
    with pytest.raises(ValueError, match="two distinct"):
        describe_game_differences(a, a)


def test_shared_console_labels_are_not_equivalent_version_proof():
    a = GameEvidence("a", "Story", (
        GameVersionEvidence("one", "DS", "Collector"),
        GameVersionEvidence("two", "DS", "Original"),
    ), (("Old Story", "DS"),))
    b = GameEvidence("b", "Story II", (
        GameVersionEvidence("three", "DS", "Remake"),
    ), ())
    summary = describe_game_differences(a, b)
    assert "Console versions recorded: Game A 2; Game B 1" in summary
    assert "Shared console labels: DS" in summary
    assert "Only Game A console labels: none" in summary
    assert "Only Game B console labels: none" in summary
    assert "Accepted source-title aliases: Game A 1; Game B 0" in summary
    assert "do not mean equivalent editions or files" in summary


def test_readonly_dialog_displays_noneditable_summary_with_pair(qapp, tmp_path):
    source = tmp_path / "demo.sqlite3"
    other = _source(source)
    original = source.read_bytes()
    backups = tmp_path / "backups"
    editor = TitleEditorPanel(source, backups, development_mode=False)
    try:
        editor.tabs.setCurrentIndex(1)
        editor.recommendations.setCurrentItem(_pair(editor, other))
        assert editor.compare_games_button.isEnabled()
        assert not editor.recommendation_rename.isEnabled()
        editor.compare_games_button.click()
        dialog = editor._compare_games_dialog
        summary = dialog.findChild(QPlainTextEdit, "comparisonDifferenceSummary")
        assert summary is not None
        assert summary.isReadOnly()
        assert summary is editor._compare_difference_summary
        assert "Shared console labels: DS" in summary.toPlainText()
        assert "Wii" in summary.toPlainText()
        assert "NOT A MERGE RECOMMENDATION" in summary.toPlainText()
        assert dialog.isVisible()
        assert editor.tabs.currentIndex() == 1
        assert source.read_bytes() == original
        assert not backups.exists()
    finally:
        editor.close()


def test_disposable_alias_updates_difference_counts_without_source_writes(
    qapp, tmp_path
):
    source = tmp_path / "original.sqlite3"
    other = _source(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    sandbox_root = editor.service.database_path.parent
    try:
        editor.recommendations.setCurrentItem(_pair(editor, other))
        assert editor._compare_recommendation_games() is True
        before = editor._compare_difference_summary.toPlainText()
        assert "Accepted source-title aliases: Game A 0; Game B 0" in before
        preview = editor.service.preview_alias(
            "demo_sonic", "Different Box Label", platform="DS",
        )
        assert editor.service.add_source_alias(
            "demo_sonic", "Different Box Label", platform="DS",
            confirmed=True, expected_state=preview.state_token,
        ).changed
        editor.refresh()
        editor.recommendations.setCurrentItem(_pair(editor, other))
        assert editor._compare_recommendation_games() is True
        updated = editor._compare_difference_summary.toPlainText()
        assert (
            "Accepted source-title aliases: Game A 1; Game B 0" in updated
            or "Accepted source-title aliases: Game A 0; Game B 1" in updated
        )
        assert editor._compare_games_dialog.isVisible()
        assert source.read_bytes() == original
    finally:
        editor.close()
    assert not sandbox_root.exists()
    assert source.read_bytes() == original


def test_filtered_recommendation_blocks_summary_and_comparison(qapp, tmp_path):
    source = tmp_path / "demo.sqlite3"
    other = _source(source)
    original = source.read_bytes()
    editor = TitleEditorPanel(source, tmp_path / "backups")
    try:
        editor.tabs.setCurrentIndex(1)
        editor.recommendations.setCurrentItem(_pair(editor, other))
        editor.recommendation_search.setText("No matching recommendation")
        assert not editor.compare_games_button.isEnabled()
        assert editor._compare_recommendation_games() is False
        assert editor._compare_difference_summary is None
        assert source.read_bytes() == original
    finally:
        editor.close()


def test_stale_recommendation_refuses_summary(qapp, tmp_path, monkeypatch):
    source = tmp_path / "original.sqlite3"
    other = _source(source)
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
            "demo_sonic", "A Distinct Other Story",
            remember_old_title=False,
        )
        assert editor.service.rename_game(
            "demo_sonic", "A Distinct Other Story",
            remember_old_title=False, confirmed=True,
            expected_state=preview.state_token,
        ).changed
        assert editor._compare_recommendation_games() is False
        assert editor._compare_difference_summary is None
        assert editor.tabs.currentIndex() == 1
        assert source.read_bytes() == original
    finally:
        editor.close()


def test_historical_decision_and_empty_library_cannot_show_summary(
    qapp, tmp_path
):
    source = tmp_path / "original.sqlite3"
    other = _source(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    try:
        _defer(editor, other)
        preview = editor.service.preview_rename(
            "demo_sonic", "A Separate Different Adventure",
            remember_old_title=False,
        )
        assert editor.service.rename_game(
            "demo_sonic", "A Separate Different Adventure",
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
        assert editor._compare_difference_summary is None
        assert source.read_bytes() == original
    finally:
        editor.close()
    single = tmp_path / "single.sqlite3"
    db = LibraryDatabase(single)
    db.initialize()
    db.create_game("Standalone Adventure", "PSP")
    unchanged = single.read_bytes()
    panel = TitleEditorPanel(single, tmp_path / "unused-backups")
    try:
        assert panel.recommendations.topLevelItemCount() == 0
        assert not panel.compare_games_button.isEnabled()
        assert panel._compare_recommendation_games() is False
        assert panel._compare_difference_summary is None
        assert single.read_bytes() == unchanged
    finally:
        panel.close()
