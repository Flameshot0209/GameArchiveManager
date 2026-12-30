"""Confirmed transfer tests use only isolated synthetic SQLite libraries."""
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3

import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.editor_demo import _demo_database
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from game_archive_manager.library.pre_import_backup import PreImportBackup
from game_archive_manager.library.version_transfer_preview import preview_version_transfer
from game_archive_manager.library import version_transfer as transfer


@pytest.fixture
def library(tmp_path):
    path = tmp_path / "library.sqlite3"
    lib = LibraryDatabase(path)
    lib.initialize()
    source = lib.create_game("Source Game", "PS2")
    preferred = lib.list_versions(source)[0]["id"]
    moving = lib.add_version(source, "Wii", "Special Edition")
    destination = lib.create_game("Destination Game", "PS3")
    target = lib.list_versions(destination)[0]["id"]
    PhysicalCollection(path).initialize()
    PhysicalCollection(path).set_copies(moving, "Sample Owner", 2)
    DigitalArchive(path).initialize()
    DigitalArchive(path).mark_imported_verified(moving)
    return path, lib, source, destination, preferred, moving, target


def _rows(path, table):
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as db:
        return tuple(sorted(db.execute(f'SELECT * FROM "{table}"'), key=repr))


def _all_data(path):
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as db:
        schema = tuple(db.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
        ))
        rows = {
            name: tuple(sorted(db.execute(f'SELECT * FROM "{name}"'), key=repr))
            for kind, name, _, _ in schema if kind == "table"
        }
        return schema, rows


def _preview(library, *, preferred=False, **kwargs):
    path, _, source, dest, source_pref, moving, _ = library
    return preview_version_transfer(path, source, dest,
                                    source_pref if preferred else moving, **kwargs)


def _execute(library, preview=None, **kwargs):
    path = library[0]
    options = {"confirmed": True, "development_mode": True, **kwargs}
    return transfer.execute_version_transfer(
        path, path.parent / "transfer_backups",
        preview if preview is not None else _preview(library), **options,
    )


def _codes(plan):
    return {item.code for item in plan.blockers}


def test_confirmed_transfer_preserves_ids_attachments_and_exact_backup(library):
    path, lib, source, dest, preferred, moving, target = library
    before = _all_data(path)
    plan = _preview(library)
    assert plan.eligible_for_further_review
    result = _execute(library, plan)

    assert result.version_id == moving
    assert result.source_game_id == source and result.destination_game_id == dest
    assert result.source_preferred_version_id == preferred
    assert result.destination_preferred_version_id == target
    backup = Path(result.backup_path)
    assert backup.parent == path.parent / "transfer_backups"
    assert _all_data(backup) == before
    PreImportBackup._validate(backup)
    assert _rows(path, "games") == before[1]["games"]
    for name in ("physical_copies", "digital_records", "digital_events", "sqlite_sequence"):
        assert _rows(path, name) == before[1][name]
    assert lib.list_versions(source) == [
        {"id": preferred, "platform": "PS2", "edition": "", "is_preferred": 1}
    ]
    by_id = {v["id"]: v for v in lib.list_versions(dest)}
    assert set(by_id) == {target, moving}
    assert by_id[moving] == {"id": moving, "platform": "Wii",
                             "edition": "Special Edition", "is_preferred": 0}
    assert by_id[target]["is_preferred"] == 1
    audit = _rows(path, "gam_editor_audit")
    assert len(audit) == 1
    assert audit[0][0] == result.audit_id and audit[0][1] == "transfer_version"
    assert json.loads(audit[0][2]) == [source, dest]
    assert json.loads(audit[0][3])["owner_game_id"] == source
    assert json.loads(audit[0][4])["owner_game_id"] == dest
    assert json.loads(audit[0][4])["version_id"] == moving
    assert set(backup.parent.iterdir()) == {backup}


def test_confirmed_preferred_transfer_uses_explicit_replacement(library):
    path, lib, source, dest, preferred, moving, target = library
    plan = _preview(library, preferred=True,
                    replacement_preferred_version_id=moving)
    result = _execute(library, plan)
    assert result.version_id == preferred
    assert result.source_preferred_version_id == moving
    assert lib.list_versions(source)[0]["is_preferred"] == 1
    assert lib.list_versions(source)[0]["id"] == moving
    assert {v["id"]: v["is_preferred"] for v in lib.list_versions(dest)} == {
        target: 1, preferred: 0
    }


@pytest.mark.parametrize("options", [
    {"confirmed": False}, {"development_mode": False},
    {"confirmed": 1}, {"development_mode": 1},
])
def test_explicit_development_and_confirmation_required(library, options):
    path = library[0]
    before = _all_data(path)
    with pytest.raises(PermissionError):
        _execute(library, **options)
    assert _all_data(path) == before
    assert not (path.parent / "transfer_backups").exists()


def test_preview_cannot_be_applied_to_a_different_library(library):
    path = library[0]
    plan = _preview(library)
    copy = path.parent / "other.sqlite3"
    shutil.copy2(path, copy)
    with pytest.raises(ValueError, match="different library"):
        transfer.execute_version_transfer(
            copy, path.parent / "transfer_backups", plan,
            development_mode=True, confirmed=True,
        )
    assert _all_data(copy) == _all_data(path)
    assert not (path.parent / "transfer_backups").exists()


def test_same_count_changed_ownership_invalidates_preview_before_backup(library):
    path, _, _, _, _, moving, _ = library
    plan = _preview(library)
    PhysicalCollection(path).set_copies(moving, "Sample Owner", 3)
    newer = _preview(library)
    assert newer.dependencies == plan.dependencies
    assert newer.state_token != plan.state_token
    before = _all_data(path)
    with pytest.raises(ValueError, match="changed since transfer review"):
        _execute(library, plan)
    assert _all_data(path) == before
    assert not (path.parent / "transfer_backups").exists()


def test_schema_change_after_review_blocks_before_backup(library):
    path = library[0]
    plan = _preview(library)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE VIEW future_view AS SELECT id FROM games")
    assert "unknown_views" in _codes(_preview(library))
    before = _all_data(path)
    with pytest.raises(ValueError, match="changed since transfer review"):
        _execute(library, plan)
    assert _all_data(path) == before
    assert not (path.parent / "transfer_backups").exists()


def test_blocked_duplicate_console_is_not_executable(library):
    path, lib, _, dest, _, _, _ = library
    lib.add_version(dest, "Wii", "Different Edition")
    plan = _preview(library)
    assert "destination_console_exists" in _codes(plan)
    before = _all_data(path)
    with pytest.raises(ValueError, match="unresolved preflight blockers"):
        _execute(library, plan)
    assert _all_data(path) == before
    assert not (path.parent / "transfer_backups").exists()


@pytest.mark.parametrize("side", ["source", "destination"])
def test_console_qualified_identity_change_requires_review(library, side):
    path, _, source, dest, _, _, _ = library
    gid, title = ((source, "Source Game (Wii version)") if side == "source"
                  else (dest, "Destination Game (Wii version)"))
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE games SET title=? WHERE id=?", (title, gid))
    assert "title_context_change" in _codes(_preview(library))


def test_bound_package_on_retained_source_version_is_preserved(tmp_path):
    path = tmp_path / "package.sqlite3"
    _demo_database(path)
    before = _all_data(path)
    plan = preview_version_transfer(path, "demo_sonic", "demo_persona", "sonic_wii")
    assert plan.eligible_for_further_review, plan.as_text()
    assert len(plan.package_history) == 1
    assert "sonic_wii" not in plan.package_history[0].version_ids
    result = transfer.execute_version_transfer(
        path, tmp_path / "transfer_backups", plan,
        development_mode=True, confirmed=True,
    )
    assert result.version_id == "sonic_wii"
    assert _all_data(Path(result.backup_path)) == before
    for table in ("archive_packages", "archive_package_members", "gam_package_source_bindings"):
        assert _rows(path, table) == before[1][table]


def test_collision_on_existing_destination_console_blocks(library):
    path, lib, _, _, _, _, _ = library
    lib.create_game("Destination Game", "PS3")
    assert "competing_title" in _codes(_preview(library))


def test_backup_verification_failure_refuses_write_and_cleans_staging(library, monkeypatch):
    path = library[0]
    before = _all_data(path)
    plan = _preview(library)
    monkeypatch.setattr(transfer, "_state_token", lambda db: "mismatched")
    with pytest.raises(RuntimeError, match="backup does not match"):
        _execute(library, plan)
    assert _all_data(path) == before
    assert not list((path.parent / "transfer_backups").iterdir())


def test_failure_after_version_update_rolls_back_and_keeps_good_backup(library, monkeypatch):
    path = library[0]
    before = _all_data(path)
    plan = _preview(library)

    def fail(db, audit):
        assert db.execute("SELECT game_id FROM game_versions WHERE id=?",
                          (plan.version.version_id,)).fetchone()[0] == plan.destination.game_id
        raise RuntimeError("injected audit failure")

    monkeypatch.setattr(transfer, "_record_audit", fail)
    with pytest.raises(RuntimeError, match="injected audit failure"):
        _execute(library, plan)
    assert _all_data(path) == before
    backups = list((path.parent / "transfer_backups").iterdir())
    assert len(backups) == 1 and backups[0].suffix == ".sqlite3"
    assert _all_data(backups[0]) == before
    PreImportBackup._validate(backups[0])


def test_unexpected_attachment_mutation_rolls_back(library, monkeypatch):
    path = library[0]
    before = _all_data(path)
    original = transfer._record_audit

    def mutate(db, audit):
        original(db, audit)
        db.execute("UPDATE physical_copies SET quantity=99")

    monkeypatch.setattr(transfer, "_record_audit", mutate)
    with pytest.raises(RuntimeError, match="outside the reviewed operation"):
        _execute(library)
    assert _all_data(path) == before


def test_existing_audit_preserved_and_each_backup_unique(library):
    path, lib, source, dest, _, moving, _ = library
    unrelated = lib.create_game("Unrelated Game", "GBA")
    editor = LibraryTitleEditor(path, path.parent / "edit_backups", development_mode=True)
    editor.add_source_alias(unrelated, "Other Label", confirmed=True)
    previous_audit = _rows(path, "gam_editor_audit")
    first = _execute(library)
    reverse = preview_version_transfer(path, dest, source, moving)
    assert reverse.eligible_for_further_review
    second = _execute(library, reverse)
    assert second.backup_path != first.backup_path
    assert Path(first.backup_path).is_file() and Path(second.backup_path).is_file()
    audit = _rows(path, "gam_editor_audit")
    assert set(previous_audit) <= set(audit)
    assert len(audit) == len(previous_audit) + 2


def test_successful_preview_cannot_be_replayed(library):
    path = library[0]
    plan = _preview(library)
    _execute(library, plan)
    before = _all_data(path)
    with pytest.raises(ValueError):
        _execute(library, plan)
    assert _all_data(path) == before
    assert len(list((path.parent / "transfer_backups").iterdir())) == 1
