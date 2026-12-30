"""Native and offscreen acceptance of the disposable duplicate lifecycle."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel
from game_archive_manager.library.editor_view import TitleEditorPanel
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.duplicate_version_merge import preview_duplicate_merge
from test_logical_game_merge_preview import case
from test_duplicate_version_merge import overlapping, execute as historical_merge
from test_sandbox_logical_game_merge_gui import qapp, choose
from test_version_transfer import _all_data


def merge(editor, sample):
    _, _, source, survivor, _, preferred, retained = sample
    path = editor.service.database_path
    plan = preview_duplicate_merge(path, source, survivor,
        preferred_version_id=preferred, retained_choices=(("wii", retained),))
    assert plan.eligible_for_further_review, plan.as_text()
    return editor._execute_reviewed_duplicate_merge(path, plan)


def restore(editor, result):
    path = editor.service.database_path
    return editor._execute_reviewed_duplicate_recovery(
        path, editor._preview_duplicate_recovery(path, result.audit_id))


@pytest.mark.parametrize("keep_source", [False, True])
def test_native_duplicate_lifecycle(qapp, overlapping, monkeypatch, keep_source):
    source_path, _, source, survivor, moving, preferred, retained = overlapping
    keep = moving if keep_source else retained
    PhysicalCollection(source_path).initialize()
    PhysicalCollection(source_path).set_copies(keep, "Owner", 2)
    original = source_path.read_bytes()
    editor = DisposableTitleEditorPanel(source_path)
    path = editor.service.database_path
    root = path.parent
    baseline = editor._sandbox_baseline.read_bytes()
    before = _all_data(path)
    questions = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a: (
        questions.append(a) or QMessageBox.StandardButton.Yes))
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: pytest.fail(str(a[1:])))
    try:
        editor.show()
        qapp.processEvents()
        QTest.mouseClick(editor.duplicate_button, Qt.MouseButton.LeftButton)
        dialog = editor._duplicate_dialog
        assert dialog.isVisible()
        choose(dialog.source, source)
        choose(dialog.survivor, survivor)
        assert set(dialog.choices) == {"wii"}
        assert not dialog.review()
        assert not dialog.execute_button.isEnabled()
        choose(dialog.choices["wii"], keep)
        assert dialog.preferred.currentData() is None
        assert dialog.preferred.findData(retained if keep_source else moving) < 0
        choose(dialog.preferred, keep)
        raw = path.read_bytes()
        QTest.mouseClick(dialog.preview_button, Qt.MouseButton.LeftButton)
        assert dialog.details.isReadOnly() and dialog.execute_button.isEnabled(), dialog.status.text()
        assert path.read_bytes() == raw
        QTest.mouseClick(dialog.execute_button, Qt.MouseButton.LeftButton)
        qapp.processEvents()
        assert not dialog.isVisible() and editor._game_id() == survivor
        report = editor.change_report()
        assert len(report.retired_games) == len(report.retired_duplicate_versions) == 1
        assert len(report.transferred_versions) == (2 if keep_source else 1)
        assert len(report.changed_preferences) == 1
        assert report.change_count == (5 if keep_source else 4), report.as_text()
        assert not report.deleted_versions and len(report.operations) == 1
        assert editor.show_change_review()
        assert "Retired duplicate console versions" in editor._change_review_text.toPlainText()
        QTest.mouseClick(editor.duplicate_recovery_button, Qt.MouseButton.LeftButton)
        undo = editor._duplicate_recovery_dialog
        assert undo.isVisible() and undo.merge.count() == 2
        assert editor._session_merge_choices(path) == ()
        undo.merge.setCurrentIndex(1)
        raw = path.read_bytes()
        QTest.mouseClick(undo.preview_button, Qt.MouseButton.LeftButton)
        assert undo.execute_button.isEnabled(), undo.status.text()
        assert path.read_bytes() == raw
        QTest.mouseClick(undo.execute_button, Qt.MouseButton.LeftButton)
        qapp.processEvents()
        assert not undo.isVisible() and editor._game_id() == source
        report = editor.change_report()
        assert report.change_count == 0 and len(report.operations) == 2
        assert not report.retired_duplicate_versions and len(report.recovered_merges) == 1
        assert "Net changes: 0" in editor._change_review_text.toPlainText()
        assert len(questions) == 2 and all(q[-1] == QMessageBox.StandardButton.No for q in questions)
        after = _all_data(path)
        for table in before[1]:
            if table != "gam_editor_audit":
                assert after[1][table] == before[1][table]
        assert source_path.read_bytes() == original
        assert editor._sandbox_baseline.read_bytes() == baseline
        assert editor.open_duplicate_recovery()
        assert editor._duplicate_recovery_dialog.merge.count() == 1
    finally:
        editor.close()
    assert not root.exists() and source_path.read_bytes() == original


def test_ordinary_editor_has_no_duplicate_controls(qapp, overlapping, tmp_path):
    panel = TitleEditorPanel(overlapping[0], tmp_path / "unused", development_mode=True)
    try:
        assert not hasattr(panel, "duplicate_button")
        assert not hasattr(panel, "duplicate_recovery_button")
    finally:
        panel.close()


@pytest.mark.parametrize("kind", ["edition", "dependency"])
def test_blocked_review(qapp, overlapping, kind):
    path, _, source, survivor, moving, preferred, retained = overlapping
    if kind == "edition":
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE game_versions SET edition='Distinct Edition' WHERE id=?", (retained,))
    else:
        PhysicalCollection(path).initialize()
        PhysicalCollection(path).set_copies(moving, "Owner", 1)
    editor = DisposableTitleEditorPanel(path)
    try:
        assert editor.open_duplicate_merge()
        d = editor._duplicate_dialog
        choose(d.source, source)
        choose(d.survivor, survivor)
        choose(d.choices["wii"], retained)
        choose(d.preferred, preferred)
        assert not d.review()
        assert not d.execute_button.isEnabled()
        assert ("edition" if kind == "edition" else "physical_copies") in d.details.toPlainText()
    finally:
        editor.close()


def test_selection_cancel_and_stale_confirmation(qapp, overlapping, monkeypatch):
    _, _, source, survivor, moving, preferred, retained = overlapping
    editor = DisposableTitleEditorPanel(overlapping[0])
    try:
        assert editor.open_duplicate_merge()
        d = editor._duplicate_dialog
        choose(d.source, source)
        choose(d.survivor, survivor)
        choose(d.choices["wii"], retained)
        choose(d.preferred, preferred)
        assert d.review()
        raw = editor.service.database_path.read_bytes()
        monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.No)
        assert not d.confirm()
        def changed(*a):
            choose(d.choices["wii"], moving)
            return QMessageBox.StandardButton.Yes
        monkeypatch.setattr(QMessageBox, "question", changed)
        assert not d.confirm()
        assert d.preview is None and not d.execute_button.isEnabled()
        assert editor.service.database_path.read_bytes() == raw
        assert not editor.service.backup_directory.exists()
    finally:
        editor.close()


def test_unrelated_rename_and_stale_recovery(qapp, overlapping, monkeypatch):
    path, lib, *_ = overlapping
    other = lib.create_game("Other Quest", "DS")
    LibraryTitleEditor(path, path.parent / "prior", development_mode=True).add_source_alias(
        other, "Old Quest", confirmed=True)
    editor = DisposableTitleEditorPanel(path)
    try:
        result = merge(editor, overlapping)
        assert editor.open_duplicate_recovery()
        d = editor._duplicate_recovery_dialog
        choose(d.merge, result.audit_id)
        assert d.review()
        editor.service.rename_game(other, "Updated Quest", remember_old_title=False, confirmed=True)
        monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
        monkeypatch.setattr(QMessageBox, "warning", lambda *a: None)
        assert not d.confirm()
        assert "changed since duplicate recovery review" in d.status.text()
        assert d.review() and d.confirm()
        report = editor.change_report()
        assert report.change_count == 1 and len(report.renamed) == 1
        assert len(report.recovered_merges) == 1 and len(report.operations) == 3
    finally:
        editor.close()


@pytest.mark.parametrize("kind", ["missing", "corrupt", "source_hardlink"])
def test_backup_isolation(qapp, overlapping, kind):
    editor = DisposableTitleEditorPanel(overlapping[0])
    try:
        result = merge(editor, overlapping)
        backup = Path(result.backup_path)
        backup.unlink()
        if kind == "corrupt":
            backup.write_bytes(b"invalid database")
        elif kind == "source_hardlink":
            backup.hardlink_to(overlapping[0])
        assert editor.open_duplicate_recovery()
        d = editor._duplicate_recovery_dialog
        choose(d.merge, result.audit_id)
        raw = editor.service.database_path.read_bytes()
        assert not d.review() and not d.execute_button.isEnabled()
        assert editor.service.database_path.read_bytes() == raw
    finally:
        editor.close()


@pytest.mark.parametrize("kind", ["missing_merge", "wrong_choice", "missing_recovery", "wrong_link", "wrong_ids", "bool_flag"])
def test_report_refuses_forged_evidence(qapp, overlapping, kind):
    editor = DisposableTitleEditorPanel(overlapping[0])
    try:
        result = merge(editor, overlapping)
        aid = result.audit_id
        if kind in {"missing_recovery", "wrong_link", "wrong_ids", "bool_flag"}:
            aid = restore(editor, result).audit_id
        with closing(sqlite3.connect(editor.service.database_path)) as db, db:
            if kind in {"missing_merge", "missing_recovery"}:
                db.execute("DELETE FROM gam_editor_audit WHERE id=?", (aid,))
            else:
                payload = json.loads(db.execute(
                    "SELECT after_json FROM gam_editor_audit WHERE id=?", (aid,)).fetchone()[0])
                if kind == "wrong_choice":
                    payload["retained_choices"] = [["wii", "missing"]]
                elif kind == "wrong_link":
                    payload["merge_audit_id"] = "missing"
                elif kind == "wrong_ids":
                    payload["restored_version_ids"] = []
                else:
                    payload["game_versions"][0][4] = bool(payload["game_versions"][0][4])
                db.execute("UPDATE gam_editor_audit SET after_json=? WHERE id=?", (json.dumps(payload), aid))
        with pytest.raises(ValueError):
            editor.change_report()
    finally:
        editor.close()


def test_historical_consolidation_not_exposed(qapp, overlapping):
    result = historical_merge(overlapping)
    editor = DisposableTitleEditorPanel(overlapping[0])
    try:
        assert editor.open_duplicate_recovery()
        assert editor._duplicate_recovery_dialog.merge.count() == 1
        with pytest.raises(PermissionError, match="this disposable session"):
            editor._preview_duplicate_recovery(editor.service.database_path, result.audit_id)
        assert editor.change_report().change_count == 0
    finally:
        editor.close()
