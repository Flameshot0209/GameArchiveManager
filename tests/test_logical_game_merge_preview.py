"""Logical game merge planning never modifies the reviewed library."""
from contextlib import closing
import sqlite3

import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from game_archive_manager.library.logical_game_merge_preview import preview_logical_game_merge


@pytest.fixture
def case(tmp_path):
    path = tmp_path / "library.sqlite3"
    lib = LibraryDatabase(path)
    lib.initialize()
    source = lib.create_game("Sample Game", "PS2")
    moving = lib.add_version(source, "Wii", "Special Edition")
    survivor = lib.create_game("sample game", "PS3")
    preferred = lib.list_versions(survivor)[0]["id"]
    return path, lib, source, survivor, moving, preferred


def preview(case, **kwargs):
    path, _, source, survivor, _, preferred = case
    kwargs.setdefault("preferred_version_id", preferred)
    return preview_logical_game_merge(path, source, survivor, **kwargs)


def codes(plan):
    return {b.code for b in plan.blockers}


def counts(plan):
    return {d.table: d.records for d in plan.dependencies}


def test_matching_titles_disjoint_consoles_are_review_only(case):
    path, lib, source, survivor, moving, preferred = case
    before = path.read_bytes()
    plan = preview(case)
    assert plan.eligible_for_further_review, plan.as_text()
    assert plan.source.game_id == source and plan.survivor.game_id == survivor
    assert {v.version_id for v in plan.proposed_versions} == {
        v["id"] for gid in (source, survivor) for v in lib.list_versions(gid)}
    assert [v.version_id for v in plan.proposed_versions if v.preferred] == [preferred]
    assert next(v for v in plan.proposed_versions if v.version_id == moving).edition == "Special Edition"
    assert "Matching titles are not proof of equivalence" in plan.as_text()
    assert "No merge, write, deletion, backup" in plan.as_text()
    assert plan.state_token == preview(case).state_token
    assert path.read_bytes() == before
    assert set(path.parent.iterdir()) == {path}


@pytest.mark.parametrize("choice", [None, "unknown"])
def test_preference_requires_explicit_owned_version(case, choice):
    plan = preview(case, preferred_version_id=choice)
    assert "preferred_required" in codes(plan)
    assert plan.preferred_version_id is None


def test_preference_can_be_source_version(case):
    plan = preview(case, preferred_version_id=case[4])
    assert plan.eligible_for_further_review
    assert [v.version_id for v in plan.proposed_versions if v.preferred] == [case[4]]


@pytest.mark.parametrize("edition", ["Special Edition", "Different Edition"])
def test_duplicate_console_versions_are_never_collapsed(case, edition):
    extra = case[1].add_version(case[3], " wII ", edition)
    plan = preview(case)
    assert "duplicate_console" in codes(plan)
    assert {v.version_id for v in plan.conflicts[0].versions} == {extra, case[4]}
    assert len(plan.proposed_versions) == 4


def test_different_title_and_third_candidate_block(case):
    path, lib, source, _, _, _ = case
    lib.create_game("Sample Game", "GBA")
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE games SET title='Sample Game II' WHERE id=?", (source,))
    assert {"title_policy", "competing_title"} <= codes(preview(case))


def test_console_qualifier_context_change_blocks(case):
    path, _, source, survivor, _, _ = case
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE games SET title='Sample Game (PS2 version)' WHERE id IN (?,?)", (source, survivor))
    assert "title_context_change" in codes(preview(case))


def test_copy_and_digital_evidence_reported_without_file_claims(case):
    path, _, _, _, moving, _ = case
    PhysicalCollection(path).initialize()
    PhysicalCollection(path).set_copies(moving, "Sample Owner", 2)
    DigitalArchive(path).initialize()
    DigitalArchive(path).mark_imported_verified(moving)
    before = path.read_bytes()
    plan = preview(case)
    assert plan.eligible_for_further_review, plan.as_text()
    assert counts(plan)["physical_copies"] == 1
    assert counts(plan)["digital_records"] == 1
    assert counts(plan)["digital_events"] == 1
    assert "no files inspected" in plan.as_text()
    assert path.read_bytes() == before


def test_alias_and_saved_decisions_block(case):
    path, _, source, survivor, _, _ = case
    editor = LibraryTitleEditor(path, path.parent / "backups", development_mode=True)
    editor.add_source_alias(source, "Historic Label", platform="PS2", confirmed=True)
    editor.keep_separate(source, survivor, reason="Distinct titles", confirmed=True)
    editor.review_later((source, survivor), "similar_title", "example-signature", confirmed=True)
    before = path.read_bytes()
    plan = preview(case)
    assert {"alias_history", "keep_separate", "deferred_history", "audit_history"} <= codes(plan)
    assert counts(plan)["game_title_aliases"] == 1
    assert path.read_bytes() == before


def test_unknown_schema_objects_and_stale_evidence(case):
    path = case[0]
    original = preview(case)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE future_records (id TEXT PRIMARY KEY)")
        db.execute("CREATE TRIGGER future_trigger AFTER UPDATE ON games BEGIN SELECT 1; END")
        db.execute("CREATE VIEW future_view AS SELECT id FROM games")
    before = path.read_bytes()
    plan = preview(case)
    assert {"unknown_tables", "unknown_triggers", "unknown_views"} <= codes(plan)
    assert plan.state_token != original.state_token
    assert path.read_bytes() == before


def test_invalid_id_or_missing_database_is_not_created(case):
    path, _, source, survivor, _, _ = case
    with pytest.raises(ValueError, match="distinct"):
        preview_logical_game_merge(path, source, source)
    with pytest.raises(ValueError, match="no longer exists"):
        preview_logical_game_merge(path, source, "missing")
    missing = path.parent / "missing.sqlite3"
    with pytest.raises(FileNotFoundError):
        preview_logical_game_merge(missing, source, survivor)
    assert not missing.exists()


def test_real_synthetic_import_provenance_blocks_retirement(tmp_path):
    from game_archive_manager.library.import_workflow_demo import prepare_demo_environment
    from game_archive_manager.library.import_mapping import prepare_import
    from game_archive_manager.library.transactional_import import ImportDecision, execute_approved_import

    path, source_file = prepare_demo_environment(tmp_path)
    lib = LibraryDatabase(path)
    source = lib.list_games()[0]["id"]
    preferred = lib.list_versions(source)[0]["id"]
    survivor = lib.create_game("Different Title", "PS3")
    plan = prepare_import(source_file)
    decisions = [
        ImportDecision(row.source_row, "use_version", version_id=preferred)
        if i == 0 else ImportDecision(row.source_row, "skip")
        for i, row in enumerate(plan.rows)
    ]
    execute_approved_import(plan, decisions, database_path=path,
                            backup_directory=tmp_path / "import_backups")
    before, original = path.read_bytes(), source_file.read_bytes()
    merge = preview_logical_game_merge(path, source, survivor, preferred_version_id=preferred)
    assert "import_history" in codes(merge)
    assert counts(merge)["spreadsheet_import_rows"] == 1
    assert path.read_bytes() == before
    assert source_file.read_bytes() == original


def test_package_members_and_bindings_block_merge(tmp_path):
    from game_archive_manager.library.editor_demo import _demo_database
    path = tmp_path / "package_demo.sqlite3"
    _demo_database(path)
    before = path.read_bytes()
    plan = preview_logical_game_merge(path, "demo_sonic", "demo_persona",
                                     preferred_version_id="sonic_wii")
    assert "package_history" in codes(plan)
    assert counts(plan)["archive_package_members"] == 1
    assert counts(plan)["gam_package_source_bindings"] == 1
    assert path.read_bytes() == before


def test_same_count_identity_edit_invalidates_token(case):
    path, _, source, _, _, _ = case
    old = preview(case)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE games SET title='Sample Game II' WHERE id=?", (source,))
    new = preview(case)
    assert old.state_token != new.state_token
    assert "title_policy" in codes(new)
