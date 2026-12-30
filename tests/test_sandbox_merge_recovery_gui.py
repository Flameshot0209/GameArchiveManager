"""Recovery dialog and net report acceptance with synthetic disposable libraries."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel
from game_archive_manager.library.editor_view import TitleEditorPanel
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from game_archive_manager.library.logical_game_merge_preview import preview_logical_game_merge
from game_archive_manager.library.logical_game_merge import execute_logical_game_merge
from test_sandbox_logical_game_merge_gui import qapp, sample, choose, execute
from test_sandbox_version_transfer_gui import _rows


def review(editor, result):
    assert editor.open_merge_recovery()
    dialog = editor._recovery_dialog
    choose(dialog.merge, result.audit_id)
    assert dialog.review_recovery(), dialog.status.text()
    return dialog


def test_native_undo_merge_and_net_zero_report(qapp, sample, monkeypatch):
    source, retired, survivor, _, _, _ = sample
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    path = editor.service.database_path
    root = path.parent
    baseline = editor._sandbox_baseline.read_bytes()
    tables = ("games", "game_versions", "physical_copies", "digital_records", "digital_events")
    original_rows = {t: _rows(path, t) for t in tables}
    confirmations = []
    monkeypatch.setattr(QMessageBox, "question", lambda *args: (
        confirmations.append(args) or QMessageBox.StandardButton.Yes))
    try:
        merged = execute(editor, sample)
        editor.refresh(selected_id=survivor)
        assert editor.change_report().retired_games
        assert editor.show_change_review()
        editor.show()
        qapp.processEvents()
        QTest.mouseClick(editor.recovery_button, Qt.MouseButton.LeftButton)
        dialog = editor._recovery_dialog
        assert dialog.isVisible()
        choose(dialog.merge, merged.audit_id)
        assert not dialog.execute_button.isEnabled()
        before = path.read_bytes()
        QTest.mouseClick(dialog.preview_button, Qt.MouseButton.LeftButton)
        assert dialog.execute_button.isEnabled(), dialog.status.text()
        assert dialog.details.isReadOnly()
        assert retired in dialog.details.toPlainText()
        assert path.read_bytes() == before
        QTest.mouseClick(dialog.execute_button, Qt.MouseButton.LeftButton)
        qapp.processEvents()
        assert not dialog.isVisible()
        assert editor._game_id() == retired
        assert len(confirmations) == 1 and confirmations[0][-1] == QMessageBox.StandardButton.No
        assert all(_rows(path, t) == rows for t, rows in original_rows.items())
        report = editor.change_report()
        assert report.change_count == 0
        assert not report.retired_games and not report.transferred_versions and not report.changed_preferences
        assert len(report.recovered_merges) == 1 and merged.audit_id in report.recovered_merges[0]
        assert len(report.operations) == 2
        assert "Reversed merges" in editor._change_review_text.toPlainText()
        assert "Net changes: 0" in editor._change_review_text.toPlainText()
        assert len(list((root / "backups").glob("master_library.pre_recovery.*"))) == 1
        assert editor.open_merge_recovery()
        assert editor._recovery_dialog.merge.count() == 1
        assert not editor._recovery_dialog.preview_button.isEnabled()
        assert source.read_bytes() == original
        assert editor._sandbox_baseline.read_bytes() == baseline
    finally:
        editor.close()
    assert not root.exists()
    assert source.read_bytes() == original


def test_no_recovery_in_ordinary_editor(qapp, sample, tmp_path):
    panel = TitleEditorPanel(sample[0], tmp_path / "unused", development_mode=True)
    try:
        assert not hasattr(panel, "recovery_button")
    finally:
        panel.close()


def test_cancellation_and_selection_invalidation(qapp, sample, monkeypatch):
    editor = DisposableTitleEditorPanel(sample[0])
    try:
        result = execute(editor, sample)
        d = review(editor, result)
        path = editor.service.database_path
        old = path.read_bytes()
        monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.No)
        assert not d.confirm_recovery()
        def changed(*a):
            d.merge.setCurrentIndex(0)
            return QMessageBox.StandardButton.Yes
        monkeypatch.setattr(QMessageBox, "question", changed)
        assert not d.confirm_recovery()
        assert path.read_bytes() == old
        assert not list(editor.service.backup_directory.glob("master_library.pre_recovery.*"))
    finally:
        editor.close()


def test_stale_review_and_unrelated_rename_preserved(qapp, sample, monkeypatch):
    # Establish the optional alias schema before the merge. Recovery must
    # still refuse an unrelated rename that creates a new schema afterward.
    LibraryTitleEditor(sample[0], sample[0].parent / "prior_backups", development_mode=True).add_source_alias(
        sample[5], "Other Historical Label", confirmed=True)
    editor = DisposableTitleEditorPanel(sample[0])
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: None)
    try:
        result = execute(editor, sample)
        d = review(editor, result)
        editor.service.rename_game(sample[5], "Revised Other Quest", confirmed=True)
        assert not d.confirm_recovery()
        assert "changed since recovery review" in d.status.text()
        assert d.review_recovery() and d.confirm_recovery()
        report = editor.change_report()
        assert report.change_count == 2 and len(report.renamed) == 1
        assert len(report.aliases_added) == 1 and "Other Quest" in report.aliases_added[0]
        assert len(report.recovered_merges) == 1 and len(report.operations) == 3
        assert not report.retired_games
    finally:
        editor.close()


def test_later_subject_edit_blocks_review(qapp, sample):
    editor = DisposableTitleEditorPanel(sample[0])
    try:
        result = execute(editor, sample)
        editor.service.rename_game(sample[2], "Revised Adventure", confirmed=True)
        assert editor.open_merge_recovery()
        d = editor._recovery_dialog
        choose(d.merge, result.audit_id)
        assert not d.review_recovery()
        assert not d.execute_button.isEnabled()
        assert "changed since merge" in d.status.text()
    finally:
        editor.close()


@pytest.mark.parametrize("kind", ["missing", "wrong_bytes", "source_hardlink"])
def test_backup_guard_blocks_bad_backups(qapp, sample, kind):
    editor = DisposableTitleEditorPanel(sample[0])
    try:
        result = execute(editor, sample)
        backup = Path(result.backup_path)
        backup.unlink()
        if kind == "wrong_bytes":
            backup.write_bytes(b"not a database")
        elif kind == "source_hardlink":
            # The synthetic source is on the same temp filesystem.
            backup.hardlink_to(sample[0])
        old = editor.service.database_path.read_bytes()
        assert editor.open_merge_recovery()
        d = editor._recovery_dialog
        choose(d.merge, result.audit_id)
        assert not d.review_recovery()
        assert not d.execute_button.isEnabled()
        assert editor.service.database_path.read_bytes() == old
    finally:
        editor.close()


def test_historical_merge_is_not_a_session_choice(qapp, sample, tmp_path):
    path, retired, survivor, moving, _, _ = sample
    plan = preview_logical_game_merge(path, retired, survivor, preferred_version_id=moving)
    result = execute_logical_game_merge(path, tmp_path / "historical_backups", plan,
                                        confirmed=True, development_mode=True)
    editor = DisposableTitleEditorPanel(path)
    try:
        assert editor.open_merge_recovery()
        assert editor._recovery_dialog.merge.count() == 1
        with pytest.raises(PermissionError, match="this disposable session"):
            editor._preview_merge_recovery(editor.service.database_path, result.audit_id)
        assert editor.change_report().change_count == 0
    finally:
        editor.close()


@pytest.mark.parametrize("tamper", ["wrong_link", "wrong_preference", "missing_recovery", "duplicate_recovery"])
def test_report_refuses_forged_recovery(qapp, sample, tamper):
    editor = DisposableTitleEditorPanel(sample[0])
    try:
        result = execute(editor, sample)
        path = editor.service.database_path
        plan = editor._preview_merge_recovery(path, result.audit_id)
        recovered = editor._execute_reviewed_recovery(path, plan)
        assert editor.change_report().change_count == 0
        with closing(sqlite3.connect(path)) as db, db:
            if tamper == "missing_recovery":
                db.execute("DELETE FROM gam_editor_audit WHERE id=?", (recovered.audit_id,))
            elif tamper == "duplicate_recovery":
                db.execute("INSERT INTO gam_editor_audit SELECT 'duplicate',operation,game_ids_json,before_json,after_json,created_at FROM gam_editor_audit WHERE id=?", (recovered.audit_id,))
            else:
                col = "before_json" if tamper == "wrong_link" else "after_json"
                data = json.loads(db.execute(f"SELECT {col} FROM gam_editor_audit WHERE id=?", (recovered.audit_id,)).fetchone()[0])
                if tamper == "wrong_link":
                    data["merge_audit_id"] = "unrelated"
                else:
                    data["game_versions"][0][4] = 0 if data["game_versions"][0][4] else 1
                db.execute(f"UPDATE gam_editor_audit SET {col}=? WHERE id=?", (json.dumps(data), recovered.audit_id))
        with pytest.raises(ValueError):
            editor.change_report()
    finally:
        editor.close()


def test_independent_merges_one_reversed_and_later_edits(qapp, sample):
    path = sample[0]
    lib = LibraryDatabase(path)
    a = lib.create_game("Second Pair", "PS1")
    b = lib.create_game("second pair", "PSP")
    pref = lib.list_versions(b)[0]["id"]
    editor = DisposableTitleEditorPanel(path)
    try:
        first = execute(editor, sample)
        working = editor.service.database_path
        plan = preview_logical_game_merge(working, a, b, preferred_version_id=pref)
        second = editor._execute_reviewed_merge(working, plan)
        editor._execute_reviewed_recovery(working, editor._preview_merge_recovery(working, first.audit_id))
        editor.service.rename_game(sample[1], "Restored Adventure", remember_old_title=False, confirmed=True)
        report = editor.change_report()
        assert len(report.retired_games) == 1 and second.audit_id in report.retired_games[0]
        assert len(report.recovered_merges) == 1 and first.audit_id in report.recovered_merges[0]
        assert len(report.transferred_versions) == 1
        assert len(report.renamed) == 1
    finally:
        editor.close()


def test_new_alias_schema_after_merge_blocks_recovery(qapp, sample, monkeypatch):
    editor = DisposableTitleEditorPanel(sample[0])
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: None)
    try:
        result = execute(editor, sample)
        dialog = review(editor, result)
        editor.service.rename_game(sample[5], "Revised Other Quest", confirmed=True)
        before = editor.service.database_path.read_bytes()
        assert not dialog.confirm_recovery()
        assert "schema changed since merge" in dialog.status.text()
        assert not dialog.review_recovery()
        assert editor.service.database_path.read_bytes() == before
        assert not list(editor.service.backup_directory.glob("master_library.pre_recovery.*"))
    finally:
        editor.close()
