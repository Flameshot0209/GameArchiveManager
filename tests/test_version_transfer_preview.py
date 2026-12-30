"""Synthetic read-only transfer plans preserve identity and provenance."""
from contextlib import closing
from hashlib import sha256
import sqlite3

import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.editor_demo import _demo_database
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.import_workflow_demo import prepare_demo_environment
from game_archive_manager.library.transactional_import import (
    ImportDecision, execute_approved_import,
)
from game_archive_manager.library.version_transfer_preview import (
    preview_version_transfer,
)


@pytest.fixture
def library(tmp_path):
    path = tmp_path / "library.sqlite3"
    lib = LibraryDatabase(path)
    lib.initialize()
    source = lib.create_game("Source Game", "PS2")
    preferred = lib.list_versions(source)[0]["id"]
    moving = lib.add_version(source, "Wii", "Special Edition")
    destination = lib.create_game("Destination Game", "PS3")
    target_preferred = lib.list_versions(destination)[0]["id"]
    return path, lib, source, destination, preferred, moving, target_preferred


def _codes(preview):
    return {item.code for item in preview.blockers}


def _counts(preview):
    return {item.table: item.records for item in preview.dependencies}


def _preview(library, **kwargs):
    path, _, source, destination, _, moving, _ = library
    return preview_version_transfer(path, source, destination, moving, **kwargs)


def _hash(path):
    return sha256(path.read_bytes()).hexdigest()


def test_nonpreferred_version_retains_both_preferred_ids_and_stable_version(library):
    path, lib, source, destination, preferred, moving, target = library
    before = _hash(path)
    plan = _preview(library)
    assert plan.eligible_for_further_review
    assert plan.source.game_id == source and plan.destination.game_id == destination
    assert plan.version.version_id == moving
    assert plan.version.platform == "Wii"
    assert plan.version.edition == "Special Edition"
    assert plan.source_preferred_after == preferred
    assert plan.destination_preferred_after == target
    assert _counts(plan)["physical_copies"] is None
    assert "No write, merge, transfer, backup or approval" in plan.as_text()
    assert _hash(path) == before
    assert {v["id"] for v in lib.list_versions(source)} == {preferred, moving}
    assert {v["id"] for v in lib.list_versions(destination)} == {target}
    assert set(path.parent.iterdir()) == {path}


def test_preferred_transfer_requires_explicit_remaining_source_version(library):
    path, _, source, destination, preferred, moving, target = library
    before = _hash(path)
    missing = preview_version_transfer(path, source, destination, preferred)
    assert "replacement_required" in _codes(missing)
    assert missing.source_preferred_after is None
    wrong = preview_version_transfer(
        path, source, destination, preferred, replacement_preferred_version_id=target
    )
    assert "replacement_required" in _codes(wrong)
    chosen = preview_version_transfer(
        path, source, destination, preferred, replacement_preferred_version_id=moving
    )
    assert chosen.eligible_for_further_review
    assert chosen.source_preferred_after == moving
    assert chosen.destination_preferred_after == target
    assert _hash(path) == before


def test_nonpreferred_transfer_cannot_change_preference(library):
    assert "unexpected_replacement" in _codes(
        _preview(library, replacement_preferred_version_id=library[4])
    )


def test_last_source_version_is_not_a_transfer(library):
    path, lib, _, destination, _, _, _ = library
    source = lib.create_game("One Console", "GBA")
    moving = lib.list_versions(source)[0]["id"]
    assert "last_source_version" in _codes(
        preview_version_transfer(path, source, destination, moving)
    )


@pytest.mark.parametrize("edition", ["Special Edition", "Different Edition"])
def test_existing_destination_console_requires_separate_review(library, edition):
    lib, destination = library[1], library[3]
    lib.add_version(destination, " wII ", edition)
    assert "destination_console_exists" in _codes(_preview(library))


def test_wrong_owner_and_missing_identity_are_rejected(library):
    path, _, source, destination, _, moving, target = library
    with pytest.raises(ValueError, match="distinct"):
        preview_version_transfer(path, source, source, moving)
    with pytest.raises(ValueError, match="does not belong"):
        preview_version_transfer(path, source, destination, target)
    with pytest.raises(ValueError, match="no longer exists"):
        preview_version_transfer(path, source, "missing", moving)


def test_physical_and_digital_history_are_reported_without_writes(library):
    path, _, _, _, _, moving, _ = library
    PhysicalCollection(path).initialize()
    PhysicalCollection(path).set_copies(moving, "Sample Owner", 2)
    DigitalArchive(path).initialize()
    DigitalArchive(path).mark_imported_verified(moving)
    before = _hash(path)
    plan = _preview(library)
    assert plan.eligible_for_further_review
    assert _counts(plan)["physical_copies"] == 1
    assert _counts(plan)["digital_records"] == 1
    assert _counts(plan)["digital_events"] == 1
    assert "no files inspected" in plan.as_text()
    assert _hash(path) == before


def test_valid_retained_import_history_is_preserved_by_preview(tmp_path):
    path, source_file = prepare_demo_environment(tmp_path)
    lib = LibraryDatabase(path)
    source = lib.list_games()[0]["id"]
    preferred = lib.list_versions(source)[0]["id"]
    moving = lib.add_version(source, "Wii")
    destination = lib.create_game("Different Title", "PS3")
    plan = prepare_import(source_file)
    decisions = [
        ImportDecision(row.source_row, "use_version", version_id=preferred)
        if i == 0 else ImportDecision(row.source_row, "skip")
        for i, row in enumerate(plan.rows)
    ]
    execute_approved_import(plan, decisions, database_path=path,
                            backup_directory=tmp_path / "import_backups")
    before = _hash(path)
    before_source = _hash(source_file)
    preview = preview_version_transfer(path, source, destination, moving)
    assert preview.eligible_for_further_review
    assert _counts(preview)["spreadsheet_import_rows"] == 1
    assert len(preview.import_history) == 1
    assert preview.import_history[0].version_id == preferred
    assert "Original import game IDs" in preview.as_text()
    assert _hash(path) == before
    assert _hash(source_file) == before_source


def test_real_package_and_immutable_binding_are_reported(tmp_path):
    path = tmp_path / "package_demo.sqlite3"
    _demo_database(path)
    before = _hash(path)
    preview = preview_version_transfer(
        path, "demo_sonic", "demo_persona", "sonic_ds",
        replacement_preferred_version_id="sonic_wii",
    )
    assert preview.eligible_for_further_review, preview.as_text()
    assert _counts(preview)["archive_package_members"] == 1
    assert _counts(preview)["gam_package_source_bindings"] == 1
    assert len(preview.package_history) == 1
    assert set(preview.package_history[0].version_ids) == {"sonic_ds", "zelda_ds"}
    assert _hash(path) == before


def test_saved_aliases_and_decisions_cannot_be_reinterpreted(library):
    path, _, source, destination, _, _, _ = library
    editor = LibraryTitleEditor(path, path.parent / "edit_backups", development_mode=True)
    editor.add_source_alias(source, "Earlier Source Label", confirmed=True)
    editor.keep_separate(source, destination, reason="Distinct games", confirmed=True)
    editor.review_later((source, destination), "similar_title", "example-signature",
                        confirmed=True)
    before = _hash(path)
    preview = _preview(library)
    assert {"alias_policy", "keep_separate", "deferred_review"} <= _codes(preview)
    assert _counts(preview)["game_title_aliases"] == 1
    assert _counts(preview)["gam_editor_separate"] == 1
    assert _counts(preview)["gam_editor_deferred_subjects"] == 1
    assert _hash(path) == before


def test_competing_title_or_alias_requires_review(library):
    path, lib, _, _, _, _, _ = library
    competitor = lib.create_game("Destination Game (Wii version)", "Wii")
    assert "competing_title" in _codes(_preview(library))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE games SET title='Other Game' WHERE id=?", (competitor,))
    editor = LibraryTitleEditor(path, path.parent / "edit_backups", development_mode=True)
    # Use an unrelated scoped alias, then change the destination title externally
    # to create a synthetic collision; the editor would otherwise reject it.
    editor.add_source_alias(competitor, "Alternate Destination", platform="Wii", confirmed=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE games SET title='Alternate Destination' WHERE id=?", (library[3],))
    assert "competing_alias" in _codes(_preview(library))


def test_unknown_table_and_trigger_fail_closed(library):
    path = library[0]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE future_records (id TEXT PRIMARY KEY)")
        db.execute("CREATE TRIGGER future_trigger AFTER UPDATE ON games BEGIN SELECT 1; END")
    before = _hash(path)
    preview = _preview(library)
    assert {"unknown_tables", "unknown_triggers"} <= _codes(preview)
    assert _hash(path) == before


def test_invalid_preferred_state_blocks(library):
    path, _, source, _, _, _, _ = library
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE game_versions SET is_preferred=0 WHERE game_id=?", (source,))
    assert "invalid_preferences" in _codes(_preview(library))


def test_missing_database_not_created(tmp_path):
    path = tmp_path / "absent.sqlite3"
    with pytest.raises(FileNotFoundError):
        preview_version_transfer(path, "source", "destination", "moving")
    assert not path.exists()


def test_unknown_schema_version_refused(library):
    path = library[0]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA user_version=2")
    before = _hash(path)
    with pytest.raises(ValueError, match="schema v1"):
        _preview(library)
    assert _hash(path) == before
