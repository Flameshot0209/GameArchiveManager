"""Hypothetical alias alternatives never authorize or modify a transfer."""
from contextlib import closing
import sqlite3

import pytest
from PySide6.QtWidgets import QApplication

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel
from game_archive_manager.library.version_transfer_preview import preview_version_transfer
from game_archive_manager.library.version_transfer import execute_version_transfer


@pytest.fixture
def case(tmp_path):
    path = tmp_path / "library.sqlite3"
    core = LibraryDatabase(path)
    core.initialize()
    source = core.create_game("Source Adventure", "PS2")
    retained = core.list_versions(source)[0]["id"]
    moving = core.add_version(source, "Wii")
    dest = core.create_game("Destination Quest", "PS3")
    target = core.list_versions(dest)[0]["id"]
    editor = LibraryTitleEditor(path, tmp_path / "edit_backups", development_mode=True)
    return path, core, editor, source, dest, retained, moving, target


def _preview(case):
    path, _, _, source, dest, _, moving, _ = case
    return preview_version_transfer(path, source, dest, moving)


def _alias(case, owner, scope, name="Historical Label"):
    case[2].add_source_alias(owner, name, platform=scope, confirmed=True)


def test_moving_console_alias_shows_stable_id_and_both_outcomes(case):
    path, _, _, source, dest, retained, moving, _ = case
    _alias(case, source, "Wii")
    before = path.read_bytes()
    with closing(sqlite3.connect(path)) as db:
        original = db.execute("SELECT id,created_at FROM game_title_aliases").fetchone()
    plan = _preview(case)
    assert not plan.eligible_for_further_review
    assert "alias_policy" in {b.code for b in plan.blockers}
    row, = plan.alias_reconciliation
    assert (row.alias_id, row.created_at) == original
    assert row.original_version_ids == (moving,)
    keep, move = row.alternatives
    assert keep.owner == source and not keep.covered_version_ids and keep.conflicts
    assert move.owner == dest and move.scope == "Wii"
    assert move.covered_version_ids == (moving,) and not move.conflicts
    assert "not approval" in plan.as_text()
    assert "No option is selected or approved" in plan.as_text()
    with pytest.raises(ValueError, match="unresolved preflight blockers"):
        execute_version_transfer(path, path.parent / "transfer_backups", plan,
                                 confirmed=True, development_mode=True)
    assert not (path.parent / "transfer_backups").exists()
    assert path.read_bytes() == before


@pytest.mark.parametrize("side", ["source", "destination"])
def test_global_alias_displays_changed_coverage_and_explicit_narrowing(case, side):
    path, _, _, source, dest, retained, moving, target = case
    _alias(case, source if side == "source" else dest, "")
    before = path.read_bytes()
    plan = _preview(case)
    row, = plan.alias_reconciliation
    assert not plan.eligible_for_further_review
    keep = row.alternatives[0]
    if side == "source":
        assert set(row.original_version_ids) == {retained, moving}
        assert keep.covered_version_ids == (retained,)
        assert len(row.alternatives) == 3
        assert row.alternatives[-1].owner == dest
        assert row.alternatives[-1].covered_version_ids == (moving,)
    else:
        assert row.original_version_ids == (target,)
        assert set(keep.covered_version_ids) == {target, moving}
        assert len(row.alternatives) == 3
    assert path.read_bytes() == before


def test_canonical_collision_is_reported_in_reassignment(case):
    path, core, _, source, dest, _, _, _ = case
    _alias(case, source, "Wii")
    third = core.create_game("Historical Label", "GBA")
    row, = _preview(case).alias_reconciliation
    assert any(third in reason for reason in row.alternatives[-1].conflicts)
    assert not _preview(case).eligible_for_further_review


def test_equivalent_competing_alias_is_reported(case):
    path, core, _, source, dest, _, _, _ = case
    _alias(case, source, "Wii", "Historical Label (Wii version)")
    third = core.create_game("Different Game", "Wii")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("INSERT INTO game_title_aliases VALUES (?,?,?,?,?)",
                   ("legacy-alias", third, "Historical Label", "Wii", "synthetic"))
    row, = _preview(case).alias_reconciliation
    assert any("legacy-alias" in reason for reason in row.alternatives[-1].conflicts)


def test_existing_retained_scope_needs_no_new_reconciliation(case):
    path, _, _, source, _, retained, _, _ = case
    _alias(case, source, "PS2")
    plan = _preview(case)
    assert plan.eligible_for_further_review
    assert not plan.alias_reconciliation
    assert plan.retained_aliases[0].retained_version_ids == (retained,)


def test_missing_scope_does_not_become_approved(case):
    _, _, _, _, dest, _, moving, _ = case
    _alias(case, dest, "Wii")
    plan = _preview(case)
    row, = plan.alias_reconciliation
    assert not row.original_version_ids
    assert row.alternatives[0].covered_version_ids == (moving,)
    assert not plan.eligible_for_further_review


def test_native_dialog_shows_alias_alternatives_but_disables_confirmation(case):
    path, _, _, source, dest, _, moving, _ = case
    _alias(case, source, "Wii")
    original = path.read_bytes()
    app = QApplication.instance() or QApplication([])
    editor = DisposableTitleEditorPanel(path)
    root = editor.service.database_path.parent
    try:
        working = editor.service.database_path
        before = working.read_bytes()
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
        details = dialog.details.toPlainText()
        assert "Alias reconciliation — hypothetical alternatives only" in details
        assert "Reassign only to moving console" in details
        assert moving in details
        assert not dialog.execute_button.isEnabled()
        assert not dialog.confirm_transfer()
        assert working.read_bytes() == before
        assert editor.change_report().change_count == 0
    finally:
        editor.close()
    assert not root.exists()
    assert path.read_bytes() == original
