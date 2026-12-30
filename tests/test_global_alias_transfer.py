"""Conservative destination global alias narrowing in disposable libraries."""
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
    moving = core.add_version(source, "Wii")
    dest = core.create_game("Destination Quest", "PS3")
    retained = core.list_versions(dest)[0]["id"]
    editor = LibraryTitleEditor(path, tmp_path / "edit_backups", development_mode=True)
    editor.add_source_alias(dest, "Historic Destination", confirmed=True)
    editor.add_source_alias(dest, "Second Destination", confirmed=True)
    return path, core, editor, source, dest, moving, retained


def _rows(path, table):
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as db:
        return tuple(sorted(db.execute(f'SELECT * FROM "{table}"'), key=repr))


def _preview(case, chosen=True, **options):
    path, _, _, source, dest, moving, _ = case
    return preview_version_transfer(path, source, dest, moving,
                                    narrow_destination_aliases=chosen, **options)


def _execute(case, plan=None):
    path = case[0]
    return transfer.execute_version_transfer(path, path.parent / "transfer_backups",
                                             plan if plan is not None else _preview(case),
                                             confirmed=True, development_mode=True)


def test_narrowing_preserves_ids_and_original_console_coverage(case):
    path, _, _, source, dest, moving, retained = case
    rows = _rows(path, "game_title_aliases")
    before = path.read_bytes()
    assert not _preview(case, False).eligible_for_further_review
    plan = _preview(case)
    assert plan.eligible_for_further_review, plan.as_text()
    assert len(plan.narrowed_aliases) == 2
    assert {n.retained_version_id for n in plan.narrowed_aliases} == {retained}
    assert path.read_bytes() == before
    result = _execute(case, plan)
    assert _rows(Path(result.backup_path), "game_title_aliases") == rows
    assert _rows(path, "game_title_aliases") == tuple(sorted(
        (aid, gid, name, "PS3", stamp) for aid, gid, name, scope, stamp in rows))
    with closing(sqlite3.connect(path)) as db:
        assert source_game_ids(db, "Historic Destination", "PS3") == {dest}
        assert not source_game_ids(db, "Historic Destination", "Wii")


def test_source_global_and_multiple_destination_versions_remain_blocked(case):
    path, core, editor, source, dest, _, _ = case
    core.add_version(dest, "GBA")
    plan = _preview(case)
    assert "exactly one original version" in plan.as_text()
    assert not plan.eligible_for_further_review
    editor.add_source_alias(source, "Global Source", confirmed=True)
    assert "Global alias" in _preview(case).as_text()


def test_combined_optins_require_real_selected_moving_aliases(case):
    plan = _preview(case, reassign_moving_aliases=True)
    assert not plan.eligible_for_further_review
    assert "No source aliases exclusively scoped" in plan.as_text()


def test_same_label_scoped_alias_blocks_narrowing(case):
    _, _, editor, _, dest, _, _ = case
    editor.add_source_alias(dest, "Historic Destination", platform="PS3", confirmed=True)
    plan = _preview(case)
    assert not plan.eligible_for_further_review
    assert "duplicate an existing alias" in plan.as_text()


def test_original_import_retains_exact_history(case):
    path, _, _, _, dest, _, retained = case
    file = path.parent / "source.csv"
    file.write_text("Game Title,Preferred Platform,Downloaded / Archived\nHistoric Destination,PS3,No\n", encoding="utf-8")
    plan = prepare_import(file)
    decisions = [ImportDecision(plan.rows[0].source_row, "use_version", version_id=retained)]
    execute_approved_import(plan, decisions, database_path=path,
                            backup_directory=path.parent / "import_backups")
    history = _rows(path, "spreadsheet_import_rows")
    _execute(case)
    before = path.read_bytes()
    result = execute_approved_import(plan, decisions, database_path=path,
                                    backup_directory=path.parent / "repeat_backups")
    assert result.already_imported == 1 and result.backup_path is None
    assert _rows(path, "spreadsheet_import_rows") == history
    assert path.read_bytes() == before


def test_historical_label_on_other_version_blocks(case):
    path, _, editor, source, dest, moving, retained = case
    # Record an earlier matching label on the moving version, before a global
    # destination alias exists. Exact-source provenance must remain meaningful.
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM game_title_aliases")
    editor.add_source_alias(source, "Historic Destination", platform="Wii", confirmed=True)
    file = path.parent / "source.csv"
    file.write_text("Game Title,Preferred Platform,Downloaded / Archived\nHistoric Destination,Wii,No\n", encoding="utf-8")
    plan = prepare_import(file)
    execute_approved_import(plan, [ImportDecision(plan.rows[0].source_row, "use_version", version_id=moving)],
                            database_path=path, backup_directory=path.parent / "import_backups")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM game_title_aliases")
    editor.add_source_alias(dest, "Historic Destination", confirmed=True)
    preview = _preview(case)
    assert not preview.eligible_for_further_review
    assert "conflicting historical source coverage" in preview.as_text()


def test_rollback_on_unreviewed_alias_edit(case, monkeypatch):
    path = case[0]
    before = path.read_bytes()
    original = transfer._record_audit
    def mutate(db, row):
        original(db, row)
        if row[1] == "narrow_destination_aliases":
            db.execute("UPDATE game_title_aliases SET created_at='unreviewed'")
    monkeypatch.setattr(transfer, "_record_audit", mutate)
    with pytest.raises(RuntimeError):
        _execute(case)
    assert path.read_bytes() == before


def test_native_scope_review_and_sandbox_report(case, monkeypatch):
    path, _, _, source, dest, moving, _ = case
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
        dialog.narrow_aliases.setChecked(True)
        assert dialog.preview is None
        assert dialog.review_transfer() and dialog.execute_button.isEnabled()
        assert "Explicitly selected global alias narrowing" in dialog.details.toPlainText()
        def confirm(*args):
            confirmations.append(args)
            return QMessageBox.StandardButton.Yes
        monkeypatch.setattr(QMessageBox, "question", confirm)
        assert dialog.confirm_transfer()
        assert "Explicit alias scope changes:\n" in confirmations[0][2]
        report = editor.change_report()
        assert len(report.narrowed_aliases) == 2
        assert report.change_count == 3
        assert not report.reassigned_aliases
        assert not report.aliases_added
        assert path.read_bytes() == original
        with closing(sqlite3.connect(editor.service.database_path)) as db, db:
            db.execute("UPDATE game_title_aliases SET platform='Wii' WHERE source_title='Historic Destination'")
        with pytest.raises(ValueError, match="Existing source aliases"):
            editor.change_report()
    finally:
        editor.close()
    assert not root.exists()
    assert path.read_bytes() == original
