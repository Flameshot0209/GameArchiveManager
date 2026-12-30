"""Unified recovery history and guarded dispatch across all supported types."""
from contextlib import closing
from dataclasses import replace
import sqlite3
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel
from game_archive_manager.library.editor_view import TitleEditorPanel
from game_archive_manager.library.logical_game_merge_preview import (
    preview_logical_game_merge, preview_distinct_edition_merge,
)
from game_archive_manager.library.duplicate_version_merge import preview_duplicate_merge
from game_archive_manager.library.record_deletion import preview_record_deletion
from test_sandbox_logical_game_merge_gui import qapp, choose
from test_version_transfer import _all_data


@pytest.fixture
def sample(tmp_path):
    path = tmp_path / "library.sqlite3"
    lib = LibraryDatabase(path)
    lib.initialize()
    specs = {}
    for kind in ("ordinary", "duplicate", "distinct"):
        title = f"{kind} adventure"
        source = lib.create_game(title, "PS2")
        moving = lib.add_version(source, "Wii", "Special Edition")
        survivor = lib.create_game(title, "PS3")
        preferred = lib.list_versions(survivor)[0]["id"]
        extra = None
        if kind != "ordinary":
            extra = lib.add_version(survivor, "Wii",
                                    "Special Edition" if kind == "duplicate" else "Collector Edition")
        specs[kind] = (source, survivor, moving, preferred, extra)
    removed = lib.create_game("Removed Quest", "DS")
    unrelated = lib.create_game("Unrelated Quest", "GBA")
    # Ensure subsequent rename does not create a new schema.
    LibraryTitleEditor(path, tmp_path / "prior", development_mode=True).add_source_alias(
        unrelated, "Former Quest", confirmed=True)
    return path, specs, removed, unrelated


def perform(editor, sample, kind):
    _, specs, removed, _ = sample
    path = editor.service.database_path
    if kind == "deletion":
        plan = preview_record_deletion(path, removed)
        assert plan.eligible_for_further_review, plan.as_text()
        return editor._execute_reviewed_deletion(path, plan)
    source, survivor, moving, preferred, extra = specs[kind]
    if kind == "duplicate":
        plan = preview_duplicate_merge(path, source, survivor, preferred_version_id=preferred,
                                       retained_choices=(("wii", extra),))
        execute = editor._execute_reviewed_duplicate_merge
    elif kind == "distinct":
        plan = preview_distinct_edition_merge(path, source, survivor, preferred_version_id=preferred)
        execute = editor._execute_reviewed_distinct_merge
    else:
        plan = preview_logical_game_merge(path, source, survivor, preferred_version_id=preferred)
        execute = editor._execute_reviewed_merge
    assert plan.eligible_for_further_review, plan.as_text()
    return execute(path, plan)


def test_native_unified_recovery_all_four_operations(qapp, sample, monkeypatch):
    source, _, _, other = sample
    raw = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    path = editor.service.database_path
    root = path.parent
    baseline = editor._sandbox_baseline.read_bytes()
    before = _all_data(path)
    answers = []
    monkeypatch.setattr(QMessageBox, "question", lambda *args: (
        answers.append(args) or QMessageBox.StandardButton.Yes))
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: pytest.fail(str(a[1:])))
    try:
        results = [perform(editor, sample, k) for k in ("ordinary", "duplicate", "distinct", "deletion")]
        editor.service.rename_game(other, "Updated Quest", remember_old_title=False, confirmed=True)
        editor.refresh()
        editor.show()
        qapp.processEvents()
        assert editor.show_change_review()
        for result in results:
            QTest.mouseClick(editor.session_recovery_button, Qt.MouseButton.LeftButton)
            d = editor._session_recovery_dialog
            assert d.isVisible()
            assert sum(e.reviewable for e in d.entries.values()) == 4 - len(answers)
            assert sum(e.state == "unsupported" for e in d.entries.values()) == 1
            assert not d.execute_button.isEnabled()
            choose(d.operation, result.audit_id)
            old = path.read_bytes()
            QTest.mouseClick(d.preview_button, Qt.MouseButton.LeftButton)
            assert d.details.isReadOnly() and d.execute_button.isEnabled(), d.status.text()
            assert result.audit_id in d.details.toPlainText()
            assert path.read_bytes() == old
            QTest.mouseClick(d.execute_button, Qt.MouseButton.LeftButton)
            qapp.processEvents()
            assert not d.isVisible()
            assert answers[-1][-1] == QMessageBox.StandardButton.No
            assert result.audit_id in answers[-1][2]
        report = editor.change_report()
        assert report.change_count == 1 and len(report.renamed) == 1
        assert len(report.recovered_merges) == 3 and len(report.restored_deletions) == 1
        assert len(report.operations) == 9
        assert "Net changes: 1" in editor._change_review_text.toPlainText()
        assert editor.open_session_recovery()
        d = editor._session_recovery_dialog
        assert sum(e.state == "reversed" for e in d.entries.values()) == 4
        assert sum(e.state == "reversal" for e in d.entries.values()) == 4
        assert not any(e.reviewable for e in d.entries.values())
        for result in results:
            choose(d.operation, result.audit_id)
            assert not d.preview_button.isEnabled() and not d.execute_button.isEnabled()
            assert "Linked reversal audit" in d.details.toPlainText()
        after = _all_data(path)
        assert before[1]["game_versions"] == after[1]["game_versions"]
        assert source.read_bytes() == raw and editor._sandbox_baseline.read_bytes() == baseline
    finally:
        editor.close()
    assert not root.exists() and source.read_bytes() == raw


def test_empty_history_excludes_prior_audits_and_ordinary_editor(qapp, sample, tmp_path):
    panel = TitleEditorPanel(sample[0], tmp_path / "unused", development_mode=True)
    try:
        assert not hasattr(panel, "session_recovery_button")
    finally:
        panel.close()
    editor = DisposableTitleEditorPanel(sample[0])
    try:
        assert editor.open_session_recovery()
        d = editor._session_recovery_dialog
        assert d.operation.count() == 1 and d.entries == {}
        assert not d.preview_button.isEnabled()
        assert "No recorded operations" in d.details.toPlainText()
        result = perform(editor, sample, "ordinary")
        assert d.reload()
        choose(d.operation, result.audit_id)
        assert d.review()
        assert d.reload()
        assert d.preview is None and not d.execute_button.isEnabled()
    finally:
        editor.close()


def test_later_history_blocks_reversal_and_refresh_invalidates(qapp, sample):
    editor = DisposableTitleEditorPanel(sample[0])
    try:
        result = perform(editor, sample, "ordinary")
        assert editor.open_session_recovery()
        d = editor._session_recovery_dialog
        choose(d.operation, result.audit_id)
        assert d.review()
        entry = d.entries[result.audit_id]
        editor.service.rename_game(result.survivor_game_id, "New Adventure",
                                   remember_old_title=False, confirmed=True)
        with pytest.raises(ValueError, match="Session history changed"):
            editor._preview_session_recovery(editor.service.database_path, entry)
        assert d.reload()
        assert d.entries[result.audit_id].state == "later_history"
        assert d.entries[result.audit_id].later_audit_id
        assert not d.preview_button.isEnabled() and not d.execute_button.isEnabled()
        assert "Blocked by later identity history" in d.details.toPlainText()
    finally:
        editor.close()


def test_stale_preview_cancel_and_selection_change(qapp, sample, monkeypatch):
    editor = DisposableTitleEditorPanel(sample[0])
    try:
        first = perform(editor, sample, "ordinary")
        second = perform(editor, sample, "deletion")
        assert editor.open_session_recovery()
        d = editor._session_recovery_dialog
        choose(d.operation, first.audit_id)
        assert d.review()
        path = editor.service.database_path
        raw = path.read_bytes()
        monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.No)
        assert not d.confirm() and path.read_bytes() == raw
        def changed(*a):
            choose(d.operation, second.audit_id)
            return QMessageBox.StandardButton.Yes
        monkeypatch.setattr(QMessageBox, "question", changed)
        assert not d.confirm() and path.read_bytes() == raw
        assert d.preview is None
        assert d.review()
        editor.service.rename_game(sample[3], "Updated Quest", remember_old_title=False, confirmed=True)
        raw = path.read_bytes()
        monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
        monkeypatch.setattr(QMessageBox, "warning", lambda *a: None)
        assert not d.confirm() and path.read_bytes() == raw
        assert d.review() and d.confirm()
    finally:
        editor.close()


@pytest.mark.parametrize("kind", ["missing", "corrupt", "source_hardlink"])
def test_backup_still_requires_validation(qapp, sample, kind):
    editor = DisposableTitleEditorPanel(sample[0])
    try:
        result = perform(editor, sample, "duplicate")
        backup = Path(result.backup_path)
        backup.unlink()
        if kind == "corrupt":
            backup.write_bytes(b"not a database")
        elif kind == "source_hardlink":
            backup.hardlink_to(sample[0])
        assert editor.open_session_recovery()
        d = editor._session_recovery_dialog
        choose(d.operation, result.audit_id)
        raw = editor.service.database_path.read_bytes()
        assert d.preview_button.isEnabled()
        assert not d.review() and not d.execute_button.isEnabled()
        assert editor.service.database_path.read_bytes() == raw
    finally:
        editor.close()


def test_dispatch_refuses_forged_entry_and_mismatched_plan(qapp, sample):
    editor = DisposableTitleEditorPanel(sample[0])
    try:
        first = perform(editor, sample, "ordinary")
        second = perform(editor, sample, "deletion")
        path = editor.service.database_path
        entries = {e.audit_id: e for e in editor._session_recovery_history(path)}
        entry = entries[first.audit_id]
        raw = path.read_bytes()
        with pytest.raises(ValueError, match="Session history changed"):
            editor._preview_session_recovery(path, replace(entry, operation="merge_distinct_editions"))
        review = editor._preview_session_recovery(path, entry)
        with pytest.raises(ValueError, match="different recorded operation"):
            editor._execute_reviewed_session_recovery(path, replace(review, entry=entries[second.audit_id]))
        with pytest.raises(PermissionError, match="isolated editing copy"):
            editor._preview_session_recovery(sample[0], entry)
        assert path.read_bytes() == raw
    finally:
        editor.close()


def test_unaccounted_change_disables_history(qapp, sample, monkeypatch):
    editor = DisposableTitleEditorPanel(sample[0])
    try:
        result = perform(editor, sample, "ordinary")
        assert editor.open_session_recovery()
        d = editor._session_recovery_dialog
        choose(d.operation, result.audit_id)
        assert d.review()
        with closing(sqlite3.connect(editor.service.database_path)) as db, db:
            db.execute("DELETE FROM gam_editor_audit WHERE id=?", (result.audit_id,))
        assert not d.reload()
        assert d.entries == {} and d.preview is None
        assert not d.preview_button.isEnabled() and not d.execute_button.isEnabled()
        assert "History unavailable" in d.status.text()
    finally:
        editor.close()
