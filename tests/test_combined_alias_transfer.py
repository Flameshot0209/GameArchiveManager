"""Joint alias choices and source-global history preservation."""
from contextlib import closing
import sqlite3

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel
from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.import_provenance import moved_import_keys
from game_archive_manager.library.transactional_import import ImportDecision, execute_approved_import
from game_archive_manager.library.title_aliases import source_game_ids
from game_archive_manager.library.version_transfer_preview import preview_version_transfer
from game_archive_manager.library import version_transfer as transfer

from test_global_alias_transfer import case, _rows, _preview, _execute


def _all_choices(case):
    _, _, editor, source, _, _, _ = case
    editor.add_source_alias(source, "Old Source", confirmed=True)
    editor.add_source_alias(source, "Moving Label", platform="Wii", confirmed=True)
    return _preview(case, reassign_moving_aliases=True, narrow_source_aliases=True)


def test_all_three_alias_choices_commit_together(case):
    path, _, _, source, dest, moving, _ = case
    plan = _all_choices(case)
    before = path.read_bytes()
    aliases = _rows(path, "game_title_aliases")
    assert plan.eligible_for_further_review, plan.as_text()
    assert len(plan.alias_moves) == 1
    assert len(plan.narrowed_aliases) == 3
    assert path.read_bytes() == before
    result = _execute(case, plan)
    assert _rows(result.backup_path, "game_title_aliases") == aliases
    with closing(sqlite3.connect(path)) as db:
        assert source_game_ids(db, "Old Source", "PS2") == {source}
        assert not source_game_ids(db, "Old Source", "Wii")
        assert source_game_ids(db, "Moving Label", "Wii") == {dest}
        assert source_game_ids(db, "Historic Destination", "PS3") == {dest}
        assert ("old source", "wii") in moved_import_keys(db)
        assert db.execute("SELECT COUNT(*) FROM gam_editor_audit WHERE operation='reconcile_transfer_aliases'").fetchone()[0] == 1


def test_former_source_global_label_cannot_create_duplicate(case):
    path, _, _, _, _, _, _ = case
    _execute(case, _all_choices(case))
    incoming = path.parent / "new.csv"
    incoming.write_text("Game Title,Preferred Platform,Downloaded / Archived\nOld Source,Wii,No\n", encoding="utf-8")
    plan = prepare_import(incoming)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="historical import evidence"):
        execute_approved_import(plan, [ImportDecision(plan.rows[0].source_row, "create_game")],
                                database_path=path, backup_directory=path.parent / "new_backups")
    assert path.read_bytes() == before


def test_source_global_with_departing_import_remains_blocked(case):
    path, _, editor, source, _, moving, _ = case
    editor.add_source_alias(source, "Old Source", confirmed=True)
    file = path.parent / "source.csv"
    file.write_text("Game Title,Preferred Platform,Downloaded / Archived\nOld Source,Wii,No\n", encoding="utf-8")
    plan = prepare_import(file)
    execute_approved_import(plan, [ImportDecision(plan.rows[0].source_row, "use_version", version_id=moving)],
                            database_path=path, backup_directory=path.parent / "import_backups")
    preview = _preview(case, narrow_source_aliases=True)
    assert not preview.eligible_for_further_review
    assert "conflicting historical source coverage" in preview.as_text()


def test_source_narrowing_refuses_loss_of_console_qualified_key(case):
    _, _, editor, source, _, _, _ = case
    editor.add_source_alias(source, "Old Source (Wii version)", confirmed=True)
    preview = _preview(case, narrow_source_aliases=True)
    assert not preview.eligible_for_further_review
    assert "loses trusted title keys" in preview.as_text()


def test_multiple_remaining_source_versions_still_block(case):
    _, core, editor, source, _, _, _ = case
    editor.add_source_alias(source, "Old Source", confirmed=True)
    core.add_version(source, "GBA")
    plan = _preview(case, narrow_source_aliases=True)
    assert not plan.eligible_for_further_review
    assert "exactly one remaining version" in plan.as_text()


def test_combined_stale_review_and_rollback(case, monkeypatch):
    path = case[0]
    plan = _all_choices(case)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE game_title_aliases SET created_at='changed' WHERE source_title='Old Source'")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="changed since transfer review"):
        _execute(case, plan)
    plan = _preview(case, reassign_moving_aliases=True, narrow_source_aliases=True)
    assert plan.eligible_for_further_review
    original = transfer._record_audit
    def mutate(db, row):
        original(db, row)
        if row[1] == "reconcile_transfer_aliases":
            db.execute("UPDATE game_title_aliases SET created_at='unreviewed'")
    monkeypatch.setattr(transfer, "_record_audit", mutate)
    with pytest.raises(RuntimeError):
        _execute(case, plan)
    assert path.read_bytes() == before


def test_native_joint_review_and_report(case, monkeypatch):
    path, _, _, source, dest, moving, _ = case
    _all_choices(case)
    original = path.read_bytes()
    app = QApplication.instance() or QApplication([])
    editor = DisposableTitleEditorPanel(path)
    root = editor.service.database_path.parent
    confirmations = []
    try:
        editor.show()
        app.processEvents()
        assert editor.open_version_transfer()
        dialog = editor._transfer_dialog
        for combo, value in ((dialog.source, source), (dialog.version, moving),
                             (dialog.destination, dest)):
            combo.setCurrentIndex(combo.findData(value))
        assert dialog.review_transfer()
        assert not dialog.execute_button.isEnabled()
        for choice in (dialog.reassign_aliases, dialog.narrow_aliases, dialog.narrow_source):
            choice.setChecked(True)
        assert dialog.review_transfer() and dialog.execute_button.isEnabled()
        assert "Source narrowing removes coverage" in dialog.details.toPlainText()
        def confirm(*args):
            confirmations.append(args)
            return QMessageBox.StandardButton.Yes
        monkeypatch.setattr(QMessageBox, "question", confirm)
        assert dialog.confirm_transfer()
        assert "removes departing coverage" in confirmations[0][2]
        report = editor.change_report()
        assert len(report.reassigned_aliases) == 1
        assert len(report.narrowed_aliases) == 3
        assert report.change_count == 5
        assert path.read_bytes() == original
    finally:
        editor.close()
    assert not root.exists()
    assert path.read_bytes() == original

def test_former_qualified_alias_protects_both_trusted_spellings(case):
    path, _, editor, source, _, _, _ = case
    editor.add_source_alias(source, "Old Source (PS2 version)", confirmed=True)
    plan = _preview(case, narrow_source_aliases=True)
    assert plan.eligible_for_further_review, plan.as_text()
    _execute(case, plan)
    with closing(sqlite3.connect(path)) as db:
        assert {("old source", "wii"), ("old source (ps2 version)", "wii")} <= moved_import_keys(db)
