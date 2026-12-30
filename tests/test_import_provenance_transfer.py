"""Version transfers preserve exact import decisions and guard new-source duplicates."""
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import csv
import sqlite3

import pytest
from PySide6.QtWidgets import QApplication

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.import_execution import ImportExecutionDraft
from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.import_provenance import prior_import
from game_archive_manager.library.import_workflow_view import ExecutableImportReviewPanel
from game_archive_manager.library.package_database import _resolve_member
from game_archive_manager.library.package_import_coordinator import _version_from_source_decision
from game_archive_manager.library.transactional_import import ImportDecision, execute_approved_import
from game_archive_manager.library.version_transfer import execute_version_transfer
from game_archive_manager.library.version_transfer_preview import preview_version_transfer


def _csv(path, title="Source Adventure", status="Yes"):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("Game Title", "Preferred Platform", "Downloaded / Archived"))
        writer.writerow((title, "Wii", status))
    return prepare_import(path)


def _rows(path, table):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return tuple(sorted(db.execute(f'SELECT * FROM "{table}"'), key=repr))


def _hash(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def _setup(root, action="add_version"):
    path = root / "library.sqlite3"
    core = LibraryDatabase(path)
    core.initialize()
    DigitalArchive(path).initialize()
    PhysicalCollection(path).initialize()
    destination = core.create_game("Destination Quest", "PS3")
    third = core.create_game("Other Game", "GBA")
    source_plan = _csv(root / "original.csv")
    row = source_plan.rows[0].source_row
    if action == "create_game":
        decision = ImportDecision(row, action)
    else:
        source = core.create_game("Source Adventure", "PS2")
        if action == "add_version":
            decision = ImportDecision(row, action, game_id=source)
        else:
            moving = core.add_version(source, "Wii")
            decision = ImportDecision(row, action, version_id=moving)
    execute_approved_import(source_plan, [decision], database_path=path,
                            backup_directory=root / "initial_backup")
    source = next(g["id"] for g in core.list_games() if g["title"] == "Source Adventure")
    if action == "create_game":
        core.add_version(source, "PS2")
    versions = core.list_versions(source)
    moving = next(v["id"] for v in versions if v["platform"] == "Wii")
    retained = next(v["id"] for v in versions if v["platform"] == "PS2")
    replacement = retained if action == "create_game" else None
    PhysicalCollection(path).set_copies(moving, "Sample Owner", 2)
    return path, source_plan, decision, source, destination, third, moving, replacement


def _move(case, root):
    path, _, _, source, destination, _, moving, replacement = case
    preview = preview_version_transfer(path, source, destination, moving,
                                       replacement_preferred_version_id=replacement)
    assert preview.eligible_for_further_review, preview.as_text()
    assert len(preview.import_history) == 1
    assert preview.import_history[0].version_id == moving
    assert "Original import game IDs" in preview.as_text()
    return execute_version_transfer(path, root / "transfer_backups", preview,
                                    confirmed=True, development_mode=True)


def _repeat(path, plan, backup):
    draft = ImportExecutionDraft(plan, database_path=path, backup_directory=backup)
    for row in plan.rows:
        draft.reuse_previous_import(row.source_row)
    return draft.execute(confirmed=True)


@pytest.mark.parametrize("action", ["create_game", "add_version", "use_version"])
def test_transfer_and_exact_reimport_preserve_original_mapping(tmp_path, action):
    case = _setup(tmp_path, action)
    path, plan, decision, source, destination, _, moving, _ = case
    before = {table: _rows(path, table) for table in
              ("spreadsheet_import_rows", "digital_records", "digital_events", "physical_copies")}
    original_file = _hash(plan.source_file)
    result = _move(case, tmp_path)
    assert result.version_id == moving
    assert _rows(Path(result.backup_path), "spreadsheet_import_rows") == before["spreadsheet_import_rows"]
    assert all(_rows(path, table) == rows for table, rows in before.items())
    assert moving in {v["id"] for v in LibraryDatabase(path).list_versions(destination)}
    assert moving not in {v["id"] for v in LibraryDatabase(path).list_versions(source)}

    draft = ImportExecutionDraft(plan, database_path=path,
                                 backup_directory=tmp_path / "repeat_backup")
    evidence = draft.prior_import_evidence(decision.source_row)
    assert evidence.original_game_id == source and evidence.current_game_id == destination
    assert evidence.moved and evidence.version_id == moving
    assert "Audited version transfer" in evidence.as_text()
    draft.reuse_previous_import(decision.source_row)
    assert draft.decisions() == (decision,)
    snapshot = _hash(path)
    repeated = draft.execute(confirmed=True)
    assert repeated.already_imported == 1
    assert repeated.created_games == repeated.added_versions == repeated.matched_versions == 0
    assert repeated.backup_path is None
    assert _hash(path) == snapshot
    assert _hash(plan.source_file) == original_file
    assert not (tmp_path / "repeat_backup").exists()


def test_exact_reimport_cannot_rewrite_historical_add_target(tmp_path):
    case = _setup(tmp_path)
    path, plan, decision, _, destination, _, _, _ = case
    _move(case, tmp_path)
    before = _hash(path)
    with pytest.raises(ValueError, match="previously attached to another game"):
        execute_approved_import(
            plan, [ImportDecision(decision.source_row, "add_version", game_id=destination)],
            database_path=path, backup_directory=tmp_path / "wrong_backup",
        )
    assert _hash(path) == before
    assert not (tmp_path / "wrong_backup").exists()


@pytest.mark.parametrize("action", ["create_game", "add_version"])
def test_changed_fingerprint_old_label_requires_explicit_review(tmp_path, action):
    case = _setup(tmp_path)
    path, original, _, source, destination, _, moving, _ = case
    _move(case, tmp_path)
    new = _csv(tmp_path / "changed.csv", status="No")
    assert new.source_sha256 != original.source_sha256
    row = new.rows[0].source_row
    choice = ImportDecision(row, action, game_id=source if action == "add_version" else None)
    before = _hash(path)
    with pytest.raises(ValueError, match="historical import evidence"):
        execute_approved_import(new, [choice], database_path=path,
                                backup_directory=tmp_path / "blocked_backup")
    assert _hash(path) == before
    assert not (tmp_path / "blocked_backup").exists()
    draft = ImportExecutionDraft(new, database_path=path,
                                 backup_directory=tmp_path / "approved_backup")
    if action == "create_game":
        with pytest.raises(ValueError, match="Possible duplicate"):
            draft.create_new(row)
    else:
        with pytest.raises(ValueError, match="Historical import evidence"):
            draft.attach_version(row, source)
    draft.match_version(row, moving, confirm_title_mismatch=True)
    result = draft.execute(confirmed=True)
    assert result.matched_versions == 1
    assert not result.created_games and not result.added_versions
    assert moving in {v["id"] for v in LibraryDatabase(path).list_versions(destination)}
    assert len(_rows(path, "spreadsheet_import_rows")) == 2


def test_unaudited_owner_change_blocks_reuse_and_next_transfer(tmp_path):
    case = _setup(tmp_path)
    path, plan, decision, _, destination, third, moving, _ = case
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE game_versions SET game_id=? WHERE id=?", (destination, moving))
    before = _hash(path)
    with pytest.raises(ValueError, match="without recorded transfer"):
        execute_approved_import(plan, [decision], database_path=path,
                                backup_directory=tmp_path / "blocked_backup")
    preview = preview_version_transfer(path, destination, third, moving)
    assert not preview.eligible_for_further_review
    assert "import_provenance" in {b.code for b in preview.blockers}
    assert _hash(path) == before
    assert not (tmp_path / "blocked_backup").exists()


def test_removed_transfer_audit_blocks_exact_reimport(tmp_path):
    case = _setup(tmp_path)
    path, plan, decision, _, _, _, _, _ = case
    _move(case, tmp_path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM gam_editor_audit WHERE operation='transfer_version'")
    before = _hash(path)
    with pytest.raises(ValueError, match="without recorded transfer"):
        execute_approved_import(plan, [decision], database_path=path,
                                backup_directory=tmp_path / "blocked_backup")
    assert _hash(path) == before
    assert not (tmp_path / "blocked_backup").exists()


def test_two_transfers_and_import_between_them_preserve_both_mappings(tmp_path):
    case = _setup(tmp_path)
    path, first, _, source, destination, third, moving, _ = case
    _move(case, tmp_path)
    second = _csv(tmp_path / "intermediate.csv", title="Destination Quest")
    execute_approved_import(second, [ImportDecision(second.rows[0].source_row, "use_version",
                                                    version_id=moving)],
                            database_path=path, backup_directory=tmp_path / "second_backup")
    before = _rows(path, "spreadsheet_import_rows")
    plan = preview_version_transfer(path, destination, third, moving)
    assert plan.eligible_for_further_review, plan.as_text()
    assert len(plan.import_history) == 2
    execute_version_transfer(path, tmp_path / "transfer_backups", plan,
                             confirmed=True, development_mode=True)
    assert _rows(path, "spreadsheet_import_rows") == before
    snapshot = _hash(path)
    with closing(sqlite3.connect(path)) as db:
        a = prior_import(db, first.source_sha256, first.worksheet, first.rows[0].source_row)
        b = prior_import(db, second.source_sha256, second.worksheet, second.rows[0].source_row)
    assert (a.original_game_id, b.original_game_id) == (source, destination)
    assert a.current_game_id == b.current_game_id == third
    assert _repeat(path, first, tmp_path / "repeat1").already_imported == 1
    assert _repeat(path, second, tmp_path / "repeat2").already_imported == 1
    assert _hash(path) == snapshot


def test_package_resolvers_require_separate_review_for_moved_history(tmp_path):
    from types import SimpleNamespace
    case = _setup(tmp_path)
    path, plan, decision, _, _, _, _, _ = case
    _move(case, tmp_path)
    before = _hash(path)
    with closing(sqlite3.connect(path)) as db:
        with pytest.raises(ValueError, match="package membership requires separate"):
            _version_from_source_decision(db, plan.source_sha256, plan.worksheet,
                                          decision.source_row, "Wii")
        member = _resolve_member(db, SimpleNamespace(name="Collection", platform="Wii"),
                                 "Source Adventure", 5)
        assert member.action == "manual_review"
        assert "Historical import evidence" in member.reason
    assert _hash(path) == before


def test_native_import_review_shows_original_and_current_owner(tmp_path):
    app = QApplication.instance() or QApplication([])
    case = _setup(tmp_path)
    path, plan, decision, source, destination, _, moving, _ = case
    _move(case, tmp_path)
    snapshot = _hash(path)
    panel = ExecutableImportReviewPanel(path, tmp_path / "review_backup")
    try:
        panel.resize(1200, 800)
        panel.load_file(Path(plan.source_file))
        panel.show()
        app.processEvents()
        index = panel.filter.mapFromSource(panel.model.index(0, 0))
        panel.table.setCurrentIndex(index)
        panel.table.selectRow(index.row())
        app.processEvents()
        details = panel.details.toPlainText()
        assert "EXACT PREVIOUS IMPORT" in details
        assert f"Historical game ID: {source}" in details
        assert f"Stable version ID: {moving}" in details
        assert f"Current owner: Destination Quest [game ID: {destination}]" in details
        assert panel.reuse_selected()
        assert panel.draft.decision_for(decision.source_row) == decision
        assert _hash(path) == snapshot
        assert not (tmp_path / "review_backup").exists()
    finally:
        panel.close()

def test_original_console_group_can_reimport_but_cannot_undo_reviewed_transfer(tmp_path):
    from game_archive_manager.library.cross_console_identity import (
        consolidate_in_transaction, plan_console_identities,
    )
    path = tmp_path / "grouped.sqlite3"
    core = LibraryDatabase(path)
    core.initialize()
    DigitalArchive(path).initialize()
    source_file = tmp_path / "two_versions.csv"
    with source_file.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(("Game Title", "Preferred Platform", "Downloaded / Archived"))
        writer.writerows((("Twin Quest (PS2 version)", "PS2", "No"),
                          ("Twin Quest (Wii version)", "Wii", "Yes")))
    plan = prepare_import(source_file)
    groups = plan_console_identities(plan)
    assert len(groups) == 1
    choices = tuple(ImportDecision(row.source_row, "create_game") for row in plan.rows)
    execute_approved_import(
        plan, choices, database_path=path, backup_directory=tmp_path / "first_backup",
        in_transaction_extension=lambda db: consolidate_in_transaction(db, plan, choices, groups),
    )
    game = core.list_games()[0]["id"]
    destination = core.create_game("Different Quest", "PS3")
    moving = next(v["id"] for v in core.list_versions(game) if v["platform"] == "Wii")
    rows = _rows(path, "spreadsheet_import_rows")
    preview = preview_version_transfer(path, game, destination, moving)
    assert preview.eligible_for_further_review, preview.as_text()
    execute_version_transfer(path, tmp_path / "transfer_backups", preview,
                             confirmed=True, development_mode=True)
    assert _rows(path, "spreadsheet_import_rows") == rows
    before = _hash(path)
    # The exact unchanged source must remain a no-op, even if the historical
    # console group is proposed again. No extension should run for it.
    repeated = execute_approved_import(
        plan, choices, database_path=path, backup_directory=tmp_path / "repeat_backup",
        in_transaction_extension=lambda db: consolidate_in_transaction(db, plan, choices, groups),
        extension_will_write=lambda db: False,
    )
    assert repeated.already_imported == 2 and repeated.backup_path is None
    with closing(sqlite3.connect(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(ValueError, match="transferred version"):
            consolidate_in_transaction(db, plan, choices, groups)
        db.rollback()
    assert _hash(path) == before
    assert _rows(path, "spreadsheet_import_rows") == rows
    assert moving in {v["id"] for v in core.list_versions(destination)}


def test_transfer_audit_metadata_conflict_refuses_reimport(tmp_path):
    case = _setup(tmp_path)
    path, plan, decision, _, _, _, _, _ = case
    _move(case, tmp_path)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE gam_editor_audit SET after_json='{}' WHERE operation='transfer_version'")
    before = _hash(path)
    with pytest.raises(ValueError, match="Invalid saved transfer audit"):
        execute_approved_import(plan, [decision], database_path=path,
                                backup_directory=tmp_path / "blocked_backup")
    assert _hash(path) == before
    assert not (tmp_path / "blocked_backup").exists()


def test_workbook_distinguishes_original_and_current_game_identity(tmp_path):
    from game_archive_manager.library.spreadsheet_export import export_xlsx
    from test_spreadsheet_export import excel_rows
    case = _setup(tmp_path)
    path, _, _, source, destination, _, moving, _ = case
    _move(case, tmp_path)
    before = _hash(path)
    out = tmp_path / "export.xlsx"
    export_xlsx(path, out)
    history = excel_rows(out, "Import Provenance")[0]
    assert history["Original Game ID"] == source
    assert history["Current Game ID"] == destination
    assert history["Current Game Title"] == "Destination Quest"
    assert history["Original Title Snapshot"] == "Source Adventure"
    assert history["Original Platform Snapshot"] == "Wii"
    assert history["Version ID"] == moving
    assert next(v for v in excel_rows(out, "Console Versions")
                if v["Version ID"] == moving)["Game ID"] == destination
    assert _hash(path) == before


def test_legacy_grouping_cannot_regroup_a_transferred_version(tmp_path):
    from game_archive_manager.library.cross_console_identity import (
        ConsoleIdentityGroup, consolidate_in_transaction,
    )
    case = _setup(tmp_path, "create_game")
    path, plan, choice, _, _, _, _, _ = case
    _move(case, tmp_path)
    before = _hash(path)
    group = ConsoleIdentityGroup("Source Adventure", (choice.source_row,), ("Wii",))
    with closing(sqlite3.connect(path)) as db:
        db.execute("BEGIN IMMEDIATE")
        with pytest.raises(ValueError, match="cannot be automatically regrouped"):
            consolidate_in_transaction(db, plan, [choice], [group])
        db.rollback()
    assert _hash(path) == before
