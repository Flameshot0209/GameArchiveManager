"""Confirmed moving-console alias batch, original history and sandbox safeguards."""
from contextlib import closing
from pathlib import Path
import sqlite3

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel
from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.transactional_import import ImportDecision, execute_approved_import
from game_archive_manager.library.title_aliases import source_game_ids
from game_archive_manager.library.version_transfer_preview import preview_version_transfer
from game_archive_manager.library import version_transfer as transfer


@pytest.fixture
def case(tmp_path):
    path = tmp_path / "library.sqlite3"
    core = LibraryDatabase(path)
    core.initialize()
    DigitalArchive(path).initialize()
    source = core.create_game("Source Adventure", "PS2")
    retained = core.list_versions(source)[0]["id"]
    moving = core.add_version(source, "Wii")
    dest = core.create_game("Destination Quest", "PS3")
    other = core.create_game("Unrelated Game", "GBA")
    editor = LibraryTitleEditor(path, tmp_path / "edit_backups", development_mode=True)
    editor.add_source_alias(source, "Old Wii Adventure", platform="Wii", confirmed=True)
    editor.add_source_alias(source, "Second Wii Label", platform="Wii", confirmed=True)
    editor.add_source_alias(source, "Retained Label", platform="PS2", confirmed=True)
    return path, core, editor, source, dest, other, retained, moving


def _rows(path, table):
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as db:
        return tuple(sorted(db.execute(f'SELECT * FROM "{table}"'), key=repr))


def _preview(case, chosen=True):
    path, _, _, source, dest, _, _, moving = case
    return preview_version_transfer(path, source, dest, moving, reassign_moving_aliases=chosen)


def _execute(case, plan=None, **options):
    path = case[0]
    return transfer.execute_version_transfer(path, path.parent / "transfer_backups",
                                             plan if plan is not None else _preview(case),
                                             **{"confirmed": True, "development_mode": True, **options})


def test_explicit_joint_batch_preserves_alias_ids_and_history(case):
    path, _, _, source, dest, _, retained, moving = case
    before = path.read_bytes()
    original = _rows(path, "game_title_aliases")
    prior_audits = _rows(path, "gam_editor_audit")
    assert not _preview(case, False).eligible_for_further_review
    plan = _preview(case)
    assert plan.eligible_for_further_review, plan.as_text()
    assert len(plan.alias_moves) == 2
    assert {m.version_id for m in plan.alias_moves} == {moving}
    assert "Explicitly selected moving-console alias batch" in plan.as_text()
    assert path.read_bytes() == before
    with pytest.raises(PermissionError):
        _execute(case, plan, confirmed=False)
    result = _execute(case, plan)
    assert _rows(Path(result.backup_path), "game_title_aliases") == original
    assert set(prior_audits) <= set(_rows(path, "gam_editor_audit"))
    assert len(_rows(path, "gam_editor_audit")) == len(prior_audits) + 2
    expected = tuple(sorted((r[0], dest if r[3] == "Wii" else r[1], *r[2:])
                            for r in original))
    assert _rows(path, "game_title_aliases") == expected
    with closing(sqlite3.connect(path)) as db:
        assert source_game_ids(db, "Old Wii Adventure", "Wii") == {dest}
        assert source_game_ids(db, "Retained Label", "PS2") == {source}
    reverse = preview_version_transfer(path, dest, source, moving, reassign_moving_aliases=True)
    assert reverse.eligible_for_further_review, reverse.as_text()
    _execute(case, reverse)
    assert _rows(path, "game_title_aliases") == original


def test_global_alias_still_blocks_selected_batch(case):
    path, _, editor, source, _, _, _, _ = case
    editor.add_source_alias(source, "Global Label", confirmed=True)
    before = path.read_bytes()
    plan = _preview(case)
    assert not plan.eligible_for_further_review
    assert "Global alias" in plan.as_text()
    with pytest.raises(ValueError, match="unresolved preflight blockers"):
        _execute(case, plan)
    assert path.read_bytes() == before


def test_third_party_canonical_overlap_blocks(case):
    path, core, _, _, _, _, _, _ = case
    core.create_game("Old Wii Adventure", "GBA")
    assert "alias_policy" in {b.code for b in _preview(case).blockers}


def test_stale_batch_and_unexpected_alias_write_refused(case, monkeypatch):
    path, _, _, source, _, _, _, _ = case
    plan = _preview(case)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE game_title_aliases SET source_title='Changed Wii Label' WHERE source_title='Second Wii Label'")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="changed since transfer review"):
        _execute(case, plan)
    assert path.read_bytes() == before
    assert not (path.parent / "transfer_backups").exists()
    original = transfer._record_audit
    def mutate(db, row):
        original(db, row)
        if row[1] == "reassign_version_aliases":
            db.execute("UPDATE game_title_aliases SET created_at='unreviewed' WHERE platform='Wii'")
    monkeypatch.setattr(transfer, "_record_audit", mutate)
    with pytest.raises(RuntimeError):
        _execute(case)
    assert path.read_bytes() == before
    assert len(list((path.parent / "transfer_backups").glob("*.sqlite3"))) == 1


def test_exact_import_using_alias_remains_noop(case):
    path, _, _, source, dest, _, _, moving = case
    file = path.parent / "source.csv"
    file.write_text("Game Title,Preferred Platform,Downloaded / Archived\nOld Wii Adventure,Wii,No\n", encoding="utf-8")
    plan = prepare_import(file)
    choices = [ImportDecision(plan.rows[0].source_row, "use_version", version_id=moving)]
    execute_approved_import(plan, choices, database_path=path,
                            backup_directory=path.parent / "import_backups")
    history = _rows(path, "spreadsheet_import_rows")
    original = file.read_bytes()
    _execute(case)
    before = path.read_bytes()
    repeat = execute_approved_import(plan, choices, database_path=path,
                                    backup_directory=path.parent / "repeat_backups")
    assert repeat.already_imported == 1 and repeat.backup_path is None
    assert _rows(path, "spreadsheet_import_rows") == history
    assert path.read_bytes() == before and file.read_bytes() == original
    with closing(sqlite3.connect(path)) as db:
        assert source_game_ids(db, "Old Wii Adventure", "Wii") == {dest}


def test_native_explicit_batch_and_audit_reconciled_report(case, monkeypatch):
    path, _, _, source, dest, _, _, moving = case
    original = path.read_bytes()
    app = QApplication.instance() or QApplication([])
    editor = DisposableTitleEditorPanel(path)
    root = editor.service.database_path.parent
    answers = []
    try:
        editor.show()
        app.processEvents()
        assert editor.open_version_transfer()
        dialog = editor._transfer_dialog
        for combo, value in ((dialog.source, source), (dialog.version, moving),
                             (dialog.destination, dest)):
            index = combo.findData(value)
            assert index >= 0
            combo.setCurrentIndex(index)
        assert dialog.review_transfer()
        assert not dialog.execute_button.isEnabled()
        dialog.reassign_aliases.setChecked(True)
        assert dialog.preview is None
        assert dialog.review_transfer() and dialog.execute_button.isEnabled()
        assert "Explicitly selected moving-console alias batch" in dialog.details.toPlainText()
        def confirm(*args):
            answers.append(args)
            return QMessageBox.StandardButton.Yes
        monkeypatch.setattr(QMessageBox, "question", confirm)
        assert dialog.confirm_transfer()
        assert "Explicit alias ownership changes:\n" in answers[0][2]
        assert "Old Wii Adventure" in answers[0][2] and "Second Wii Label" in answers[0][2]
        report = editor.change_report()
        assert len(report.reassigned_aliases) == 2
        assert report.change_count == 3
        assert not report.aliases_added
        assert "Reassigned source aliases (2)" in report.as_text()
        assert path.read_bytes() == original
        with closing(sqlite3.connect(editor.service.database_path)) as db, db:
            db.execute("UPDATE game_title_aliases SET created_at='unreviewed' WHERE platform='Wii'")
        with pytest.raises(ValueError, match="Existing source aliases"):
            editor.change_report()
    finally:
        editor.close()
    assert not root.exists()
    assert path.read_bytes() == original
