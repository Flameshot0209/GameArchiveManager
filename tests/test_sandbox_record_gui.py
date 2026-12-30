"""Deletion and restoration GUI acceptance using disposable synthetic data."""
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
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.record_deletion import preview_record_deletion
from test_record_deletion import case
from test_sandbox_logical_game_merge_gui import qapp, choose
from test_version_transfer import _all_data


def remove(editor, gid, vid=None, replacement=None):
    path = editor.service.database_path
    plan = preview_record_deletion(path, gid, version_id=vid,
                                   replacement_preferred_version_id=replacement)
    assert plan.eligible_for_further_review, plan.as_text()
    return editor._execute_reviewed_deletion(path, plan)


def restore(editor, result):
    path = editor.service.database_path
    return editor._execute_reviewed_restoration(path, editor._preview_record_restoration(path, result.audit_id))


@pytest.mark.parametrize("kind,count", [("whole", 3), ("nonpreferred", 1), ("preferred", 2)])
def test_native_record_removal_restoration(qapp, case, monkeypatch, kind, count):
    source, _, gid, preferred, extra, _ = case
    original = source.read_bytes()
    editor = DisposableTitleEditorPanel(source)
    path = editor.service.database_path
    root = path.parent
    baseline = editor._sandbox_baseline.read_bytes()
    before = _all_data(path)
    questions = []
    monkeypatch.setattr(QMessageBox, "question", lambda *args: (
        questions.append(args) or QMessageBox.StandardButton.Yes))
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: pytest.fail(str(args[1:])))
    try:
        editor.show()
        qapp.processEvents()
        QTest.mouseClick(editor.deletion_button, Qt.MouseButton.LeftButton)
        d = editor._deletion_dialog
        assert d.isVisible()
        choose(d.game, gid)
        assert not d.preview_button.isEnabled()
        assert not d.execute_button.isEnabled()
        # Qt may round-trip QVariant tuple data as a list, so use the
        # returned representation rather than requiring a particular binding.
        wanted = ("whole", None) if kind == "whole" else (
            "version", preferred if kind == "preferred" else extra)
        index = next(i for i in range(d.scope.count()) if d.scope.itemData(i)
                     and tuple(d.scope.itemData(i)) == wanted)
        d.scope.setCurrentIndex(index)
        if kind == "preferred":
            assert not d.review()
            assert not d.execute_button.isEnabled()
            choose(d.replacement, extra)
        raw = path.read_bytes()
        QTest.mouseClick(d.preview_button, Qt.MouseButton.LeftButton)
        assert d.details.isReadOnly()
        assert d.execute_button.isEnabled(), d.status.text()
        assert path.read_bytes() == raw
        QTest.mouseClick(d.execute_button, Qt.MouseButton.LeftButton)
        qapp.processEvents()
        assert not d.isVisible()
        report = editor.change_report()
        assert report.change_count == count, report.as_text()
        assert len(report.deleted_games) == int(kind == "whole")
        assert len(report.deleted_versions) == (2 if kind == "whole" else 1)
        assert len(report.changed_preferences) == int(kind == "preferred")
        assert len(report.operations) == 1
        assert editor.show_change_review()
        assert "Deleted console version records" in editor._change_review_text.toPlainText()
        QTest.mouseClick(editor.restoration_button, Qt.MouseButton.LeftButton)
        d = editor._restoration_dialog
        assert d.isVisible() and d.deletion.count() == 2
        d.deletion.setCurrentIndex(1)
        raw = path.read_bytes()
        QTest.mouseClick(d.preview_button, Qt.MouseButton.LeftButton)
        assert d.execute_button.isEnabled(), d.status.text()
        assert path.read_bytes() == raw
        QTest.mouseClick(d.execute_button, Qt.MouseButton.LeftButton)
        qapp.processEvents()
        assert not d.isVisible()
        assert len(questions) == 2 and all(q[-1] == QMessageBox.StandardButton.No for q in questions)
        assert editor._game_id() == gid
        assert _all_data(path)[1]["games"] == before[1]["games"]
        assert _all_data(path)[1]["game_versions"] == before[1]["game_versions"]
        report = editor.change_report()
        assert report.change_count == 0
        assert not report.deleted_games and not report.deleted_versions
        assert len(report.restored_deletions) == 1 and len(report.operations) == 2
        assert "Net changes: 0" in editor._change_review_text.toPlainText()
        assert "Restored deletions" in editor._change_review_text.toPlainText()
        assert editor.open_record_restoration()
        assert editor._restoration_dialog.deletion.count() == 1
        assert len(list((root / "backups").glob("master_library.pre_deletion.*"))) == 1
        assert len(list((root / "backups").glob("master_library.pre_recovery.*"))) == 1
        assert source.read_bytes() == original
        assert editor._sandbox_baseline.read_bytes() == baseline
    finally:
        editor.close()
    assert not root.exists() and source.read_bytes() == original


def test_ordinary_editor_has_no_record_controls(qapp, case, tmp_path):
    panel = TitleEditorPanel(case[0], tmp_path / "unused", development_mode=True)
    try:
        assert not hasattr(panel, "deletion_button")
        assert not hasattr(panel, "restoration_button")
    finally:
        panel.close()


def test_scope_cancel_and_modal_selection_change(qapp, case, monkeypatch):
    editor = DisposableTitleEditorPanel(case[0])
    try:
        assert editor.open_record_deletion()
        d = editor._deletion_dialog
        choose(d.game, case[2])
        d.scope.setCurrentIndex(1)
        assert d.review()
        raw = editor.service.database_path.read_bytes()
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
        assert not d.confirm()
        def changed(*args):
            d.scope.setCurrentIndex(0)
            return QMessageBox.StandardButton.Yes
        monkeypatch.setattr(QMessageBox, "question", changed)
        assert not d.confirm()
        assert editor.service.database_path.read_bytes() == raw
        assert not editor.service.backup_directory.exists()
    finally:
        editor.close()


def test_dependency_blocks_review(qapp, case):
    PhysicalCollection(case[0]).initialize()
    PhysicalCollection(case[0]).set_copies(case[3], "Owner", 1)
    editor = DisposableTitleEditorPanel(case[0])
    try:
        assert editor.open_record_deletion()
        d = editor._deletion_dialog
        choose(d.game, case[2])
        d.scope.setCurrentIndex(1)
        assert not d.review()
        assert not d.execute_button.isEnabled()
        assert "physical_copies" in d.details.toPlainText()
    finally:
        editor.close()


def test_independent_deletions_and_unrelated_rename(qapp, case):
    source, _, gid, _, extra, other = case
    lib = LibraryDatabase(source)
    third = lib.create_game("Third Quest", "DS")
    # Establish alias schema before deletion; unrelated rename can now be preserved.
    LibraryTitleEditor(source, source.parent / "prior", development_mode=True).add_source_alias(
        third, "Old Third Quest", confirmed=True)
    editor = DisposableTitleEditorPanel(source)
    try:
        first = remove(editor, gid, extra)
        second = remove(editor, other)
        editor.service.rename_game(third, "Revised Third Quest", remember_old_title=False, confirmed=True)
        restore(editor, first)
        report = editor.change_report()
        assert report.change_count == 3
        assert len(report.deleted_games) == len(report.deleted_versions) == 1
        assert second.audit_id in report.deleted_games[0]
        assert first.audit_id in report.restored_deletions[0]
        assert len(report.renamed) == 1 and len(report.operations) == 4
    finally:
        editor.close()


@pytest.mark.parametrize("kind", ["missing", "corrupt", "source_hardlink"])
def test_original_backup_guard(qapp, case, kind):
    editor = DisposableTitleEditorPanel(case[0])
    try:
        result = remove(editor, case[2])
        backup = Path(result.backup_path)
        backup.unlink()
        if kind == "corrupt":
            backup.write_bytes(b"invalid")
        elif kind == "source_hardlink":
            backup.hardlink_to(case[0])
        assert editor.open_record_restoration()
        d = editor._restoration_dialog
        d.deletion.setCurrentIndex(1)
        raw = editor.service.database_path.read_bytes()
        assert not d.review()
        assert not d.execute_button.isEnabled()
        assert editor.service.database_path.read_bytes() == raw
    finally:
        editor.close()


def test_stale_restoration_review_and_cancel(qapp, case, monkeypatch):
    source, _, gid, _, extra, other = case
    LibraryTitleEditor(source, source.parent / "prior", development_mode=True).add_source_alias(
        other, "Old Quest", confirmed=True)
    editor = DisposableTitleEditorPanel(source)
    try:
        remove(editor, gid, extra)
        assert editor.open_record_restoration()
        d = editor._restoration_dialog
        d.deletion.setCurrentIndex(1)
        assert d.review()
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.No)
        raw = editor.service.database_path.read_bytes()
        assert not d.confirm()
        assert editor.service.database_path.read_bytes() == raw
        editor.service.rename_game(other, "Updated Quest", remember_old_title=False, confirmed=True)
        monkeypatch.setattr(QMessageBox, "question", lambda *args: QMessageBox.StandardButton.Yes)
        monkeypatch.setattr(QMessageBox, "warning", lambda *args: None)
        assert not d.confirm()
        assert "changed since restoration review" in d.status.text()
        assert d.review() and d.confirm()
        assert editor.change_report().change_count == 1
    finally:
        editor.close()


@pytest.mark.parametrize("kind", ["missing_delete", "forged_delete", "missing_restore", "wrong_link", "boolean_flag"])
def test_report_rejects_unaccounted_or_forged_removal(qapp, case, kind):
    editor = DisposableTitleEditorPanel(case[0])
    try:
        result = remove(editor, case[2], case[4])
        aid = result.audit_id
        if kind in {"missing_restore", "wrong_link", "boolean_flag"}:
            aid = restore(editor, result).audit_id
        with closing(sqlite3.connect(editor.service.database_path)) as db, db:
            if kind in {"missing_delete", "missing_restore"}:
                db.execute("DELETE FROM gam_editor_audit WHERE id=?", (aid,))
            else:
                data = json.loads(db.execute("SELECT after_json FROM gam_editor_audit WHERE id=?", (aid,)).fetchone()[0])
                if kind == "wrong_link":
                    data["deletion_audit_id"] = "wrong"
                elif kind == "boolean_flag":
                    data["game_versions"][0][4] = bool(data["game_versions"][0][4])
                else:
                    data["game_versions"][0][3] = "Forged Edition"
                db.execute("UPDATE gam_editor_audit SET after_json=? WHERE id=?", (json.dumps(data), aid))
        with pytest.raises(ValueError):
            editor.change_report()
    finally:
        editor.close()


def test_historical_deletion_not_exposed(qapp, case):
    from test_record_deletion import execute
    result = execute(case)
    editor = DisposableTitleEditorPanel(case[0])
    try:
        assert editor.open_record_restoration()
        assert editor._restoration_dialog.deletion.count() == 1
        with pytest.raises(PermissionError, match="this disposable session"):
            editor._preview_record_restoration(editor.service.database_path, result.audit_id)
        assert editor.change_report().change_count == 0
    finally:
        editor.close()
