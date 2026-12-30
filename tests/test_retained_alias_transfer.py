"""Retained scoped aliases remain stable across confirmed sandbox transfers."""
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
from game_archive_manager.library.version_transfer import execute_version_transfer


@pytest.fixture
def library(tmp_path):
    path = tmp_path / "synthetic.sqlite3"
    core = LibraryDatabase(path)
    core.initialize()
    DigitalArchive(path).initialize()
    source = core.create_game("Source Adventure", "PS2")
    preferred = core.list_versions(source)[0]["id"]
    moving = core.add_version(source, "Wii")
    dest = core.create_game("Destination Quest", "PS3")
    target = core.list_versions(dest)[0]["id"]
    other = core.create_game("Unrelated Game", "GBA")
    editor = LibraryTitleEditor(path, tmp_path / "edit_backups", development_mode=True)
    return path, core, editor, source, dest, other, preferred, moving, target


def _rows(path, table):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return tuple(sorted(db.execute(f'SELECT * FROM "{table}"'), key=repr))


def _aliases(case):
    _, _, editor, source, dest, _, _, _, _ = case
    editor.add_source_alias(source, "Old Source (PS2 version)", platform="PS2", confirmed=True)
    editor.add_source_alias(dest, "Old Destination", platform="PS3", confirmed=True)


def _preview(case):
    path, _, _, source, dest, _, _, moving, _ = case
    return preview_version_transfer(path, source, dest, moving)


def _execute(case, preview=None):
    path = case[0]
    return execute_version_transfer(path, path.parent / "transfer_backups",
                                    preview if preview is not None else _preview(case),
                                    confirmed=True, development_mode=True)


def test_both_retained_scopes_keep_exact_rows_and_resolution(library):
    path, core, _, source, dest, _, preferred, moving, target = library
    _aliases(library)
    before = path.read_bytes()
    aliases = _rows(path, "game_title_aliases")
    plan = _preview(library)
    assert plan.eligible_for_further_review, plan.as_text()
    assert {(a.game_id, a.platform, a.retained_version_ids) for a in plan.retained_aliases} == {
        (source, "PS2", (preferred,)), (dest, "PS3", (target,))
    }
    assert "Retained scoped aliases" in plan.as_text()
    assert "No alias is moved, created or rewritten" in plan.as_text()
    assert path.read_bytes() == before
    result = _execute(library, plan)
    assert result.version_id == moving
    assert _rows(path, "game_title_aliases") == aliases
    assert _rows(Path(result.backup_path), "game_title_aliases") == aliases
    with closing(sqlite3.connect(path)) as db:
        assert source_game_ids(db, "Old Source", "PS2") == {source}
        assert source_game_ids(db, "Old Destination", "PS3") == {dest}
        assert not source_game_ids(db, "Old Source", "Wii")
        assert not source_game_ids(db, "Old Destination", "Wii")
    assert moving in {v["id"] for v in core.list_versions(dest)}
    reverse = preview_version_transfer(path, dest, source, moving)
    assert reverse.eligible_for_further_review, reverse.as_text()
    _execute(library, reverse)
    assert _rows(path, "game_title_aliases") == aliases


@pytest.mark.parametrize("owner,scope,reason", [
    ("source", "", "Global alias"),
    ("destination", "", "Global alias"),
    ("source", "Wii", "moving console"),
    ("destination", "Wii", "moving console"),
    ("source", "DS", "lacks a retained"),
])
def test_ambiguous_or_unretained_scope_blocks_without_backup(library, owner, scope, reason):
    path, _, editor, source, dest, _, _, _, _ = library
    editor.add_source_alias(source if owner == "source" else dest, "Needs Review",
                            platform=scope, confirmed=True)
    before = path.read_bytes()
    plan = _preview(library)
    assert "alias_policy" in {b.code for b in plan.blockers}
    assert reason in plan.as_text()
    with pytest.raises(ValueError, match="unresolved preflight blockers"):
        _execute(library, plan)
    assert path.read_bytes() == before
    assert not (path.parent / "transfer_backups").exists()


def test_equivalent_alias_on_other_game_blocks_even_without_same_raw_label(library):
    path, _, editor, source, _, other, _, _, _ = library
    editor.add_source_alias(source, "Old Label (PS2 version)", platform="PS2", confirmed=True)
    # Synthetic legacy conflict; the ordinary editor would refuse this.
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO game_title_aliases VALUES (?,?,?,?,?)",
                   ("legacy-conflict", other, "Old Label", "PS2", "synthetic"))
    before = path.read_bytes()
    plan = _preview(library)
    assert "alias_policy" in {b.code for b in plan.blockers}
    assert path.read_bytes() == before


def test_retained_alias_cannot_override_third_game_canonical_identity(library):
    path, core, editor, source, _, _, _, _, _ = library
    editor.add_source_alias(source, "Old Label (PS2 version)", platform="PS2", confirmed=True)
    core.create_game("Old Label", "PS3")
    assert "alias_policy" in {b.code for b in _preview(library).blockers}


def test_alias_change_after_preview_is_stale_even_with_same_count(library):
    path, _, _, source, _, _, _, _, _ = library
    _aliases(library)
    plan = _preview(library)
    assert plan.eligible_for_further_review
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE game_title_aliases SET source_title='Different Source' WHERE game_id=?", (source,))
    newer = _preview(library)
    assert newer.eligible_for_further_review
    assert newer.dependencies == plan.dependencies
    before = path.read_bytes()
    with pytest.raises(ValueError, match="changed since transfer review"):
        _execute(library, plan)
    assert path.read_bytes() == before
    assert not (path.parent / "transfer_backups").exists()


def test_scoped_alias_imports_remain_idempotent_on_retained_console(library):
    path, _, _, source, dest, _, preferred, moving, _ = library
    _aliases(library)
    source_file = path.parent / "source.csv"
    source_file.write_text(
        "Game Title,Preferred Platform,Downloaded / Archived\n"
        "Old Source,PS2,No\nSource Adventure,Wii,No\n",
        encoding="utf-8",
    )
    plan = prepare_import(source_file)
    decisions = [ImportDecision(plan.rows[0].source_row, "use_version", version_id=preferred),
                 ImportDecision(plan.rows[1].source_row, "use_version", version_id=moving)]
    execute_approved_import(plan, decisions, database_path=path,
                            backup_directory=path.parent / "initial_import")
    original = _rows(path, "spreadsheet_import_rows")
    saved = source_file.read_bytes()
    _execute(library)
    before = path.read_bytes()
    repeated = execute_approved_import(plan, decisions, database_path=path,
                                       backup_directory=path.parent / "repeat_import")
    assert repeated.already_imported == 2 and repeated.backup_path is None
    assert path.read_bytes() == before
    assert source_file.read_bytes() == saved
    assert _rows(path, "spreadsheet_import_rows") == original
    incoming = path.parent / "changed.csv"
    incoming.write_text("Game Title,Preferred Platform,Downloaded / Archived\nOld Source,PS2,Yes\n",
                        encoding="utf-8")
    new = prepare_import(incoming)
    result = execute_approved_import(
        new, [ImportDecision(new.rows[0].source_row, "use_version", version_id=preferred)],
        database_path=path, backup_directory=path.parent / "changed_import",
    )
    assert result.matched_versions == 1 and result.created_games == 0
    with closing(sqlite3.connect(path)) as db:
        assert source_game_ids(db, "Old Source", "PS2") == {source}
        assert db.execute("SELECT game_id FROM game_versions WHERE id=?", (moving,)).fetchone() == (dest,)


def test_valid_retained_aliases_do_not_bypass_saved_decisions(library):
    _, _, editor, source, dest, _, _, _, _ = library
    _aliases(library)
    editor.keep_separate(source, dest, reason="Separate identities", confirmed=True)
    editor.review_later((source, dest), "similar_title", "example-signature", confirmed=True)
    plan = _preview(library)
    assert {"keep_separate", "deferred_review"} <= {b.code for b in plan.blockers}
    assert "alias_policy" not in {b.code for b in plan.blockers}


def test_native_disposable_review_preserves_scoped_alias_rows(library, monkeypatch):
    path, _, _, source, dest, _, _, moving, _ = library
    _aliases(library)
    original = path.read_bytes()
    app = QApplication.instance() or QApplication([])
    editor = DisposableTitleEditorPanel(path)
    root = editor.service.database_path.parent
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
        assert "Retained scoped aliases" in dialog.details.toPlainText()
        assert dialog.execute_button.isEnabled()
        monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
        assert dialog.confirm_transfer()
        assert editor.change_report().change_count == 1
        assert not editor.change_report().aliases_added
        assert _rows(editor.service.database_path, "game_title_aliases") == _rows(path, "game_title_aliases")
        assert path.read_bytes() == original
    finally:
        editor.close()
    assert not root.exists()
    assert path.read_bytes() == original
