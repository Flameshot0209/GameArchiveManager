"""Disposable merge interaction and audit-reconciled net report tests."""
from contextlib import closing
import json
import sqlite3

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel
from game_archive_manager.library.editor_view import TitleEditorPanel
from game_archive_manager.library.logical_game_merge_preview import preview_logical_game_merge
from game_archive_manager.library.version_transfer_preview import preview_version_transfer
from game_archive_manager.library.version_transfer import execute_version_transfer


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def sample(tmp_path):
    path = tmp_path / "library.sqlite3"
    lib = LibraryDatabase(path)
    lib.initialize()
    source = lib.create_game("Sample Adventure", "PS2")
    moving = lib.add_version(source, "Wii", "Special Edition")
    survivor = lib.create_game("sample adventure", "PS3")
    preferred = lib.list_versions(survivor)[0]["id"]
    other = lib.create_game("Other Quest", "GBA")
    PhysicalCollection(path).initialize()
    PhysicalCollection(path).set_copies(moving, "Sample Owner", 2)
    DigitalArchive(path).initialize()
    DigitalArchive(path).mark_imported_verified(moving)
    return path, source, survivor, moving, preferred, other


def choose(combo, value):
    index = combo.findData(value)
    assert index >= 0
    combo.setCurrentIndex(index)


def dialog_for(editor, sample, *, preferred=True):
    _, source, survivor, moving, _, _ = sample
    assert editor.open_logical_game_merge()
    dialog = editor._merge_dialog
    choose(dialog.source, source)
    choose(dialog.survivor, survivor)
    if preferred:
        choose(dialog.preferred, moving)
    return dialog


def test_native_merge_click_workflow_and_report(qapp, sample, monkeypatch):
    path, source, survivor, moving, _, other = sample
    original = path.read_bytes()
    editor = DisposableTitleEditorPanel(path)
    working = editor.service.database_path
    baseline = editor._sandbox_baseline.read_bytes()
    root = working.parent
    old = working.read_bytes()
    questions = []
    monkeypatch.setattr(QMessageBox, "question", lambda *args: (
        questions.append(args) or QMessageBox.StandardButton.Yes))
    try:
        editor.show()
        qapp.processEvents()
        assert editor.merge_button.isVisible()
        QTest.mouseClick(editor.merge_button, Qt.MouseButton.LeftButton)
        dialog = editor._merge_dialog
        assert dialog.isVisible()
        choose(dialog.source, source)
        choose(dialog.survivor, survivor)
        assert dialog.survivor.findData(source) == -1
        choose(dialog.preferred, moving)
        assert not dialog.execute_button.isEnabled()
        QTest.mouseClick(dialog.preview_button, Qt.MouseButton.LeftButton)
        assert dialog.details.isReadOnly()
        assert "Matching titles are not proof of equivalence" in dialog.details.toPlainText()
        assert dialog.execute_button.isEnabled()
        assert working.read_bytes() == old
        QTest.mouseClick(dialog.execute_button, Qt.MouseButton.LeftButton)
        qapp.processEvents()
        assert not dialog.isVisible()
        assert len(questions) == 1 and questions[0][-1] == QMessageBox.StandardButton.No
        assert source in questions[0][2] and survivor in questions[0][2]
        assert editor._game_id() == survivor
        lib = LibraryDatabase(working)
        assert {g["id"] for g in lib.list_games()} == {survivor, other}
        assert len(lib.list_versions(survivor)) == 3
        report = editor.change_report()
        assert len(report.retired_games) == 1
        assert source in report.retired_games[0] and survivor in report.retired_games[0]
        assert len(report.transferred_versions) == 2
        assert len(report.changed_preferences) == 1
        assert report.change_count == 4
        assert len(report.operations) == 1 and "merge_logical_games" in report.operations[0]
        assert editor.show_change_review()
        assert "Retired logical games (confirmed merges) (1)" in editor._change_review_text.toPlainText()
        assert "No changes are saved" in editor._change_review_text.toPlainText()
        assert len(list((root / "backups").glob("master_library.pre_merge.*.sqlite3"))) == 1
        assert editor._sandbox_baseline.read_bytes() == baseline
        assert path.read_bytes() == original
    finally:
        editor.close()
    assert not root.exists()
    assert path.read_bytes() == original


def test_only_disposable_editor_exposes_merge(qapp, sample, tmp_path):
    path = sample[0]
    old = path.read_bytes()
    for mode in (False, True):
        panel = TitleEditorPanel(path, tmp_path / "unused", development_mode=mode)
        try:
            assert not hasattr(panel, "merge_button")
        finally:
            panel.close()
    assert path.read_bytes() == old


def test_preferred_choice_and_selection_changes_require_review(qapp, sample):
    editor = DisposableTitleEditorPanel(sample[0])
    try:
        d = dialog_for(editor, sample, preferred=False)
        assert d.review_merge() and not d.execute_button.isEnabled()
        assert "explicit existing version" in d.details.toPlainText()
        choose(d.preferred, sample[3])
        assert d.preview is None
        assert d.review_merge() and d.execute_button.isEnabled()
        choose(d.preferred, sample[4])
        assert d.preview is None and not d.execute_button.isEnabled()
        assert not d.confirm_merge()
        assert editor.change_report().change_count == 0
    finally:
        editor.close()


def test_decline_and_modal_selection_change_do_not_write(qapp, sample, monkeypatch):
    editor = DisposableTitleEditorPanel(sample[0])
    path = editor.service.database_path
    old = path.read_bytes()
    try:
        d = dialog_for(editor, sample)
        assert d.review_merge() and d.execute_button.isEnabled()
        monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.No)
        assert not d.confirm_merge()
        def changed(*a):
            choose(d.preferred, sample[4])
            return QMessageBox.StandardButton.Yes
        monkeypatch.setattr(QMessageBox, "question", changed)
        assert not d.confirm_merge()
        assert path.read_bytes() == old
        assert editor.change_report().change_count == 0
    finally:
        editor.close()


def test_stale_review_rejected_after_unrelated_confirmed_edit(qapp, sample, monkeypatch):
    editor = DisposableTitleEditorPanel(sample[0])
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: None)
    try:
        d = dialog_for(editor, sample)
        assert d.review_merge() and d.execute_button.isEnabled()
        editor.service.add_source_alias(sample[5], "Other Label", confirmed=True)
        old = editor.service.database_path.read_bytes()
        assert not d.confirm_merge()
        assert "changed since merge review" in d.status.text()
        assert editor.service.database_path.read_bytes() == old
        assert not list(editor.service.backup_directory.glob("master_library.pre_merge.*"))
    finally:
        editor.close()


def test_target_guard_and_conflict_blockers(qapp, sample, monkeypatch):
    path, source, survivor, moving, _, _ = sample
    lib = LibraryDatabase(path)
    lib.add_version(survivor, "Wii", "Other Edition")
    old = path.read_bytes()
    editor = DisposableTitleEditorPanel(path)
    try:
        d = dialog_for(editor, sample)
        assert d.review_merge() and not d.execute_button.isEnabled()
        assert "Overlapping console versions" in d.details.toPlainText()
        plan = preview_logical_game_merge(path, source, survivor, preferred_version_id=moving)
        with pytest.raises(PermissionError):
            editor._execute_reviewed_merge(path, plan)
        assert path.read_bytes() == old
    finally:
        editor.close()


def execute(editor, sample):
    _, source, survivor, moving, _, _ = sample
    path = editor.service.database_path
    plan = preview_logical_game_merge(path, source, survivor, preferred_version_id=moving)
    return editor._execute_reviewed_merge(path, plan)


@pytest.mark.parametrize("tamper", ["missing_audit", "old_owner", "new_preference", "attachment"])
def test_report_refuses_unaccounted_merge_changes(qapp, sample, tamper):
    editor = DisposableTitleEditorPanel(sample[0])
    try:
        result = execute(editor, sample)
        assert len(editor.change_report().retired_games) == 1
        with closing(sqlite3.connect(editor.service.database_path)) as db, db:
            if tamper == "missing_audit":
                db.execute("DELETE FROM gam_editor_audit WHERE id=?", (result.audit_id,))
            elif tamper == "attachment":
                db.execute("UPDATE physical_copies SET quantity=99")
            else:
                col = "before_json" if tamper == "old_owner" else "after_json"
                payload = json.loads(db.execute(f"SELECT {col} FROM gam_editor_audit WHERE id=?",
                                                (result.audit_id,)).fetchone()[0])
                if tamper == "old_owner":
                    payload["game_versions"][0][1] = "wrong"
                else:
                    for row in payload["game_versions"]:
                        row[4] = 0
                db.execute(f"UPDATE gam_editor_audit SET {col}=? WHERE id=?",
                           (json.dumps(payload), result.audit_id))
        with pytest.raises(ValueError):
            editor.change_report()
    finally:
        editor.close()


def test_report_supports_later_transfer_and_alias_reconciliation(qapp, sample):
    editor = DisposableTitleEditorPanel(sample[0])
    path = editor.service.database_path
    _, source, survivor, moving, preferred, other = sample
    try:
        execute(editor, sample)
        editor.service.add_source_alias(survivor, "Moving Label", platform="Wii", confirmed=True)
        plan = preview_version_transfer(path, survivor, other, moving,
                                        replacement_preferred_version_id=preferred,
                                        reassign_moving_aliases=True)
        assert plan.eligible_for_further_review, plan.as_text()
        execute_version_transfer(path, editor.service.backup_directory, plan,
                                 confirmed=True, development_mode=True)
        report = editor.change_report()
        assert len(report.retired_games) == 1
        assert len(report.transferred_versions) == 2
        assert any(other in line and source in line for line in report.transferred_versions)
        assert len(report.aliases_added) == 1 and other in report.aliases_added[0]
        assert not report.changed_preferences
    finally:
        editor.close()


def test_report_handles_disjoint_merges_and_later_rename(qapp, sample):
    path = sample[0]
    lib = LibraryDatabase(path)
    a = lib.create_game("Second Pair", "PS1")
    b = lib.create_game("second pair", "PSP")
    pref = lib.list_versions(b)[0]["id"]
    editor = DisposableTitleEditorPanel(path)
    try:
        execute(editor, sample)
        working = editor.service.database_path
        plan = preview_logical_game_merge(working, a, b, preferred_version_id=pref)
        editor._execute_reviewed_merge(working, plan)
        editor.service.rename_game(b, "Revised Second Pair", confirmed=True)
        report = editor.change_report()
        assert len(report.retired_games) == 2
        assert len(report.renamed) == 1
        assert len(report.transferred_versions) == 3
    finally:
        editor.close()
