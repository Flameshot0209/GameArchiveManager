"""Tests for the M26 read-only disposable-session change comparison.

Fixtures use temporary SQLite files; no original Master Archive or game files.
"""
from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3

import pytest
from PySide6.QtWidgets import QApplication, QPlainTextEdit

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel
from game_archive_manager.library.sandbox_changes import summarize_sandbox_changes


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def _source(path: Path):
    library = LibraryDatabase(path)
    library.initialize()
    first = library.create_game("Sample Adventure", "PS2")
    second = library.create_game("Other Quest", "GBA")
    return first, second


def test_initial_session_report_is_empty_and_read_only(qapp, tmp_path):
    source = tmp_path / "source.sqlite3"
    _source(source)
    before = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    root = editor.service.database_path.parent
    baseline = editor._sandbox_baseline
    try:
        assert editor.review_changes_button.objectName() == "reviewSandboxChanges"
        assert root == baseline.parent
        assert baseline.is_file()
        original_baseline = baseline.read_bytes()
        working = editor.service.database_path
        original_working = working.read_bytes()
        report = editor.change_report()
        assert report.change_count == 0
        assert report.operations == ()
        assert "No net title or reconciliation changes" in report.as_text()
        assert editor.show_change_review()
        display = editor._change_review_dialog.findChild(
            QPlainTextEdit, "sandboxChangeDetails"
        )
        assert display is not None
        assert display.isReadOnly()
        assert "No changes are saved" in display.toPlainText()
        assert source.read_bytes() == before
        assert baseline.read_bytes() == original_baseline
        assert working.read_bytes() == original_working
    finally:
        editor.close()
    assert not root.exists()
    assert source.read_bytes() == before


def test_changes_report_shows_net_rename_alias_decisions_and_history(qapp, tmp_path):
    source = tmp_path / "source.sqlite3"
    first, second = _source(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    root = editor.service.database_path.parent
    baseline_before = editor._sandbox_baseline.read_bytes()
    try:
        writer = editor.service
        rename = writer.preview_rename(first, "Sample Adventure Remastered")
        result = writer.rename_game(
            first, rename.new_title, remember_old_title=True,
            confirmed=True, expected_state=rename.state_token,
        )
        assert result.changed
        alias = writer.preview_alias(first, "SA", platform="PS2")
        assert writer.add_source_alias(
            first, alias.source_title, platform="PS2", confirmed=True,
            expected_state=alias.state_token,
        ).changed
        separate = writer.preview_keep_separate(first, second, reason="Different stories")
        assert writer.keep_separate(
            first, second, reason="Different stories",
            confirmed=True, expected_state=separate.state_token,
        ).changed
        defer = writer.preview_review_later(
            (first, second), "manual_check", "synthetic-evidence",
            reason="Review after tests",
        )
        assert writer.review_later(
            (first, second), "manual_check", "synthetic-evidence",
            reason="Review after tests", confirmed=True,
            expected_state=defer.state_token,
        ).changed

        report = editor.change_report()
        assert report.change_count == 5  # rename, 2 aliases, 2 decisions
        assert len(report.renamed) == 1
        assert "Sample Adventure Remastered" in report.renamed[0]
        assert len(report.aliases_added) == 2
        assert any("'SA' [PS2]" in item for item in report.aliases_added)
        assert any("'Sample Adventure' [all consoles]" in item
                   for item in report.aliases_added)
        assert len(report.kept_separate) == 1
        assert "Different stories" in report.kept_separate[0]
        assert len(report.review_later) == 1
        assert "Review after tests" in report.review_later[0]
        assert len(report.operations) == 4
        assert "Confirmed editor operations in this session: 4" in report.as_text()
        assert source.read_bytes() == original
        assert editor._sandbox_baseline.read_bytes() == baseline_before
    finally:
        editor.close()
    assert source.read_bytes() == original
    assert not root.exists()


def test_preexisting_editor_history_is_not_counted_as_new(qapp, tmp_path):
    source = tmp_path / "source.sqlite3"
    first, _ = _source(source)
    historical = LibraryTitleEditor(
        source, tmp_path / "existing_editor_backups", development_mode=True
    )
    alias = historical.preview_alias(first, "Previously Accepted", platform="PS2")
    historical.add_source_alias(
        first, "Previously Accepted", platform="PS2", confirmed=True,
        expected_state=alias.state_token,
    )
    before = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    try:
        fresh = editor.change_report()
        assert fresh.change_count == 0
        assert fresh.operations == ()
        again = editor.service.preview_alias(first, "New Temporary Name", platform="PS2")
        editor.service.add_source_alias(
            first, "New Temporary Name", platform="PS2",
            confirmed=True, expected_state=again.state_token,
        )
        report = editor.change_report()
        assert report.change_count == 1
        assert len(report.aliases_added) == 1
        assert "New Temporary Name" in report.aliases_added[0]
        assert all("Previously Accepted" not in item for item in report.aliases_added)
        assert len(report.operations) == 1
        assert source.read_bytes() == before
    finally:
        editor.close()


def test_report_refuses_untracked_version_modification(qapp, tmp_path):
    source = tmp_path / "source.sqlite3"
    first, _ = _source(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    try:
        LibraryDatabase(editor.service.database_path).add_version(first, "Wii")
        with pytest.raises(ValueError, match="outside title-editor scope"):
            editor.change_report()
        assert source.read_bytes() == original
    finally:
        editor.close()


def test_report_refuses_removed_original_games_and_unrelated_snapshot(qapp, tmp_path):
    source = tmp_path / "source.sqlite3"
    _source(source)
    editor = DisposableTitleEditorPanel(source)
    try:
        with closing(sqlite3.connect(editor.service.database_path)) as db:
            with db:
                db.execute("DELETE FROM game_versions WHERE game_id = "
                           "(SELECT id FROM games ORDER BY id LIMIT 1)")
                db.execute("DELETE FROM games WHERE id = "
                           "(SELECT id FROM games ORDER BY id LIMIT 1)")
        with pytest.raises(ValueError, match="Logical game IDs changed"):
            editor.change_report()
    finally:
        editor.close()


def test_review_refreshes_after_confirmed_editor_rename(qapp, tmp_path):
    source = tmp_path / "source.sqlite3"
    first, _ = _source(source)
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    try:
        assert editor.show_change_review()
        assert "No net title" in editor._change_review_text.toPlainText()
        rename = editor.service.preview_rename(first, "Revised Sample Adventure")
        editor.service.rename_game(
            first, rename.new_title, confirmed=True,
            expected_state=rename.state_token,
        )
        assert editor.show_change_review()
        assert "Revised Sample Adventure" in editor._change_review_text.toPlainText()
        assert "Net changes: 2" in editor._change_review_text.toPlainText()
        assert source.read_bytes() == original
    finally:
        editor.close()


def test_comparison_cannot_open_same_file_twice(qapp, tmp_path):
    source = tmp_path / "source.sqlite3"
    _source(source)
    with pytest.raises(ValueError, match="different files"):
        summarize_sandbox_changes(source, source)


def test_report_is_independent_of_later_source_changes(qapp, tmp_path):
    source = tmp_path / "source.sqlite3"
    _source(source)
    editor = DisposableTitleEditorPanel(source)
    try:
        # The source is not part of the change-review comparison.
        LibraryDatabase(source).create_game("External Change", "Wii")
        assert editor.change_report().change_count == 0
        assert editor.change_report().operations == ()
    finally:
        editor.close()
