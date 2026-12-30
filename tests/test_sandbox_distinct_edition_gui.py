"""Disposable named-edition preservation and recovery acceptance."""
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
from game_archive_manager.library.logical_game_merge_preview import preview_distinct_edition_merge
from test_logical_game_merge_preview import case
from test_distinct_edition_merge import editions, execute as historical_merge
from test_sandbox_logical_game_merge_gui import qapp, choose
from test_version_transfer import _all_data


def merge(editor, sample):
    _, _, source, survivor, _, preferred, _ = sample
    path = editor.service.database_path
    plan = preview_distinct_edition_merge(path, source, survivor, preferred_version_id=preferred)
    assert plan.eligible_for_further_review, plan.as_text()
    return editor._execute_reviewed_distinct_merge(path, plan)


def restore(editor, result):
    path = editor.service.database_path
    return editor._execute_reviewed_distinct_recovery(
        path, editor._preview_distinct_recovery(path, result.audit_id))


@pytest.mark.parametrize("preferred_index", [4, 5, 6])
def test_native_distinct_lifecycle(qapp, editions, monkeypatch, preferred_index):
    source_path, _, source, survivor, moving, preferred, other_edition = editions
    chosen = editions[preferred_index]
    PhysicalCollection(source_path).initialize()
    for vid in (moving, other_edition):
        PhysicalCollection(source_path).set_copies(vid, "Owner", 2)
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
        QTest.mouseClick(editor.distinct_button, Qt.MouseButton.LeftButton)
        dialog = editor._distinct_dialog
        assert dialog.isVisible()
        choose(dialog.source, source)
        choose(dialog.survivor, survivor)
        assert dialog.preferred.currentData() is None
        assert dialog.review_merge() and not dialog.execute_button.isEnabled()
        assert dialog.preferred.findData(moving) >= 0
        assert dialog.preferred.findData(other_edition) >= 0
        choose(dialog.preferred, chosen)
        raw = path.read_bytes()
        QTest.mouseClick(dialog.preview_button, Qt.MouseButton.LeftButton)
        assert dialog.details.isReadOnly() and dialog.execute_button.isEnabled(), dialog.status.text()
        assert "DISTINCT-EDITION PRESERVATION" in dialog.details.toPlainText()
        assert path.read_bytes() == raw
        QTest.mouseClick(dialog.execute_button, Qt.MouseButton.LeftButton)
        qapp.processEvents()
        assert not dialog.isVisible() and editor._game_id() == survivor
        report = editor.change_report()
        assert len(report.retired_games) == 1
        assert len(report.transferred_versions) == 2
        assert len(report.changed_preferences) == int(chosen != preferred)
        assert report.change_count == 3 + int(chosen != preferred), report.as_text()
        assert not report.retired_duplicate_versions and not report.deleted_versions
        assert len(report.operations) == 1
        after = _all_data(path)
        assert {r[0] for r in after[1]["game_versions"]} == {r[0] for r in before[1]["game_versions"]}
        assert after[1]["physical_copies"] == before[1]["physical_copies"]
        assert editor.show_change_review()
        assert editor._session_merge_choices(path) == ()
        assert editor._session_merge_choices(path, duplicate=True) == ()
        QTest.mouseClick(editor.distinct_recovery_button, Qt.MouseButton.LeftButton)
        undo = editor._distinct_recovery_dialog
        assert undo.isVisible() and undo.merge.count() == 2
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
        assert len(report.recovered_merges) == 1
        assert "Net changes: 0" in editor._change_review_text.toPlainText()
        assert len(questions) == 2 and all(q[-1] == QMessageBox.StandardButton.No for q in questions)
        final = _all_data(path)
        for table in before[1]:
            if table != "gam_editor_audit":
                assert final[1][table] == before[1][table]
        assert source_path.read_bytes() == original
        assert editor._sandbox_baseline.read_bytes() == baseline
        assert editor.open_distinct_recovery()
        assert editor._distinct_recovery_dialog.merge.count() == 1
    finally:
        editor.close()
    assert not root.exists() and source_path.read_bytes() == original


def test_no_controls_in_ordinary_editor(qapp, editions, tmp_path):
    panel = TitleEditorPanel(editions[0], tmp_path / "unused", development_mode=True)
    try:
        assert not hasattr(panel, "distinct_button")
        assert not hasattr(panel, "distinct_recovery_button")
    finally:
        panel.close()


@pytest.mark.parametrize("label", ["", " special  EDITION "])
def test_ambiguous_editions_block(qapp, editions, label):
    path, _, source, survivor, _, preferred, other_edition = editions
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE game_versions SET edition=? WHERE id=?", (label, other_edition))
    editor = DisposableTitleEditorPanel(path)
    try:
        assert editor.open_distinct_merge()
        d = editor._distinct_dialog
        choose(d.source, source)
        choose(d.survivor, survivor)
        choose(d.preferred, preferred)
        assert d.review_merge() and not d.execute_button.isEnabled()
        assert "edition" in d.details.toPlainText()
    finally:
        editor.close()


def test_cancel_and_modal_selection_change(qapp, editions, monkeypatch):
    _, _, source, survivor, moving, preferred, _ = editions
    editor = DisposableTitleEditorPanel(editions[0])
    try:
        assert editor.open_distinct_merge()
        d = editor._distinct_dialog
        choose(d.source, source)
        choose(d.survivor, survivor)
        choose(d.preferred, preferred)
        assert d.review_merge() and d.execute_button.isEnabled()
        raw = editor.service.database_path.read_bytes()
        monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.No)
        assert not d.confirm_merge()
        def changed(*a):
            choose(d.preferred, moving)
            return QMessageBox.StandardButton.Yes
        monkeypatch.setattr(QMessageBox, "question", changed)
        assert not d.confirm_merge()
        assert d.preview is None and not d.execute_button.isEnabled()
        assert editor.service.database_path.read_bytes() == raw
        assert not editor.service.backup_directory.exists()
    finally:
        editor.close()


def test_unrelated_rename_and_stale_recovery(qapp, editions, monkeypatch):
    path, lib, *_ = editions
    other = lib.create_game("Other Quest", "DS")
    LibraryTitleEditor(path, path.parent / "prior", development_mode=True).add_source_alias(
        other, "Old Quest", confirmed=True)
    editor = DisposableTitleEditorPanel(path)
    try:
        result = merge(editor, editions)
        assert editor.open_distinct_recovery()
        d = editor._distinct_recovery_dialog
        choose(d.merge, result.audit_id)
        assert d.review_recovery()
        editor.service.rename_game(other, "Updated Quest", remember_old_title=False, confirmed=True)
        monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
        monkeypatch.setattr(QMessageBox, "warning", lambda *a: None)
        assert not d.confirm_recovery()
        assert "changed since recovery review" in d.status.text()
        assert d.review_recovery() and d.confirm_recovery()
        report = editor.change_report()
        assert report.change_count == 1 and len(report.renamed) == 1
        assert len(report.recovered_merges) == 1 and len(report.operations) == 3
    finally:
        editor.close()


@pytest.mark.parametrize("kind", ["missing", "corrupt", "source_hardlink"])
def test_backup_isolation(qapp, editions, kind):
    editor = DisposableTitleEditorPanel(editions[0])
    try:
        result = merge(editor, editions)
        backup = Path(result.backup_path)
        backup.unlink()
        if kind == "corrupt":
            backup.write_bytes(b"invalid database")
        elif kind == "source_hardlink":
            backup.hardlink_to(editions[0])
        assert editor.open_distinct_recovery()
        d = editor._distinct_recovery_dialog
        choose(d.merge, result.audit_id)
        raw = editor.service.database_path.read_bytes()
        assert not d.review_recovery() and not d.execute_button.isEnabled()
        assert editor.service.database_path.read_bytes() == raw
    finally:
        editor.close()


@pytest.mark.parametrize("kind", ["wrong_merge_operation", "wrong_recovery_operation",
                                  "missing_merge", "missing_recovery", "wrong_link", "bool_flag"])
def test_report_rejects_forged_evidence(qapp, editions, kind):
    editor = DisposableTitleEditorPanel(editions[0])
    try:
        result = merge(editor, editions)
        aid = result.audit_id
        if kind in {"wrong_recovery_operation", "missing_recovery", "wrong_link", "bool_flag"}:
            aid = restore(editor, result).audit_id
        with closing(sqlite3.connect(editor.service.database_path)) as db, db:
            if kind.startswith("missing"):
                db.execute("DELETE FROM gam_editor_audit WHERE id=?", (aid,))
            elif kind.startswith("wrong") and kind.endswith("operation"):
                op = "merge_logical_games" if kind == "wrong_merge_operation" else "recover_logical_game_merge"
                db.execute("UPDATE gam_editor_audit SET operation=? WHERE id=?", (op, aid))
            else:
                value = json.loads(db.execute("SELECT after_json FROM gam_editor_audit WHERE id=?", (aid,)).fetchone()[0])
                if kind == "wrong_link":
                    value["merge_audit_id"] = "missing"
                else:
                    value["game_versions"][0][4] = bool(value["game_versions"][0][4])
                db.execute("UPDATE gam_editor_audit SET after_json=? WHERE id=?", (json.dumps(value), aid))
        with pytest.raises(ValueError):
            editor.change_report()
    finally:
        editor.close()


def test_historical_merge_not_exposed(qapp, editions):
    result = historical_merge(editions)
    editor = DisposableTitleEditorPanel(editions[0])
    try:
        assert editor.open_distinct_recovery()
        assert editor._distinct_recovery_dialog.merge.count() == 1
        with pytest.raises(PermissionError, match="this disposable session"):
            editor._preview_distinct_recovery(editor.service.database_path, result.audit_id)
        assert editor.change_report().change_count == 0
    finally:
        editor.close()
