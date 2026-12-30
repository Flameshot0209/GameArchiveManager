"""Confirmed merge tests operate on synthetic libraries only."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import shutil
import sqlite3

import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from game_archive_manager.library import logical_game_merge as merge
from game_archive_manager.library import version_transfer
from game_archive_manager.library.logical_game_merge_preview import preview_logical_game_merge
from game_archive_manager.library.title_aliases import source_game_ids
from game_archive_manager.library.pre_import_backup import PreImportBackup

from test_logical_game_merge_preview import case, preview
from test_version_transfer import _all_data, _rows


def execute(case, plan=None, **kwargs):
    path = case[0]
    return merge.execute_logical_game_merge(
        path, path.parent / "merge_backups", plan if plan is not None else preview(case),
        **{"development_mode": True, "confirmed": True, **kwargs},
    )


@pytest.mark.parametrize("source_preferred", [False, True])
def test_merge_keeps_every_version_and_attachment_and_retired_identity(case, source_preferred):
    path, lib, source, survivor, moving, preferred = case
    PhysicalCollection(path).initialize()
    PhysicalCollection(path).set_copies(moving, "Sample Owner", 2)
    PhysicalCollection(path).set_copies(preferred, "Other Owner", 1)
    DigitalArchive(path).initialize()
    DigitalArchive(path).mark_imported_verified(moving)
    DigitalArchive(path).mark_imported_verified(preferred)
    unrelated = lib.create_game("Unrelated Game", "GBA")
    LibraryTitleEditor(path, path.parent / "other_backups", development_mode=True).add_source_alias(
        unrelated, "Unrelated Label", confirmed=True)
    before = _all_data(path)
    choice = moving if source_preferred else preferred
    plan = preview(case, preferred_version_id=choice)
    assert plan.eligible_for_further_review, plan.as_text()
    result = execute(case, plan)
    backup = Path(result.backup_path)
    assert backup.name.startswith("master_library.pre_merge.")
    assert _all_data(backup) == before
    PreImportBackup._validate(backup)
    assert result.retired_game_id == source and result.survivor_game_id == survivor
    assert result.preferred_version_id == choice
    assert result.retained_version_ids == tuple(sorted(v.version_id for v in plan.proposed_versions))
    assert {g["id"] for g in lib.list_games()} == {survivor, unrelated}
    assert not lib.list_versions(source)
    actual = {v["id"]: v for v in lib.list_versions(survivor)}
    assert set(actual) == set(result.retained_version_ids)
    for version in plan.proposed_versions:
        assert actual[version.version_id] == {
            "id": version.version_id, "platform": version.platform,
            "edition": version.edition, "is_preferred": int(version.version_id == choice),
        }
    after = _all_data(path)
    assert after[0] == before[0]
    for table, rows in before[1].items():
        if table not in {"games", "game_versions", "gam_editor_audit"}:
            assert after[1][table] == rows
    audit = next(row for row in after[1]["gam_editor_audit"] if row[0] == result.audit_id)
    assert audit[1] == "merge_logical_games" and json.loads(audit[2]) == [source, survivor]
    old, new = json.loads(audit[3]), json.loads(audit[4])
    assert old["retired_game_id"] == new["retired_game_id"] == source
    assert old["pre_merge_state_token"] == plan.state_token
    assert old["backup_filename"] == backup.name
    assert {tuple(row) for row in old["games"]} == {r for r in before[1]["games"] if r[0] in {source, survivor}}
    assert {tuple(row) for row in old["game_versions"]} == {r for r in before[1]["game_versions"] if r[1] in {source, survivor}}
    assert new["games"] == [[survivor, plan.survivor.title]]
    assert {tuple(row) for row in new["game_versions"]} == {r for r in after[1]["game_versions"] if r[1] == survivor}
    assert set(before[1]["gam_editor_audit"]) < set(after[1]["gam_editor_audit"])
    assert set(backup.parent.iterdir()) == {backup}
    with closing(sqlite3.connect(path)) as db:
        assert source_game_ids(db, plan.source.title, "PS2") == {survivor}
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


def test_first_merge_creates_only_reviewed_editor_extension(case):
    path = case[0]
    before = _all_data(path)
    plan = preview(case)
    result = execute(case, plan)
    assert _all_data(Path(result.backup_path)) == before
    assert len(_rows(path, "gam_editor_audit")) == 1
    with closing(sqlite3.connect(path)) as db:
        assert merge.editor_storage.validate_extension(db)


@pytest.mark.parametrize("flags", [
    {"confirmed": False}, {"confirmed": 1},
    {"development_mode": False}, {"development_mode": 1},
])
def test_explicit_boolean_approval_and_development_opt_in(case, flags):
    path = case[0]
    before = path.read_bytes()
    with pytest.raises(PermissionError):
        execute(case, **flags)
    assert path.read_bytes() == before
    assert not (path.parent / "merge_backups").exists()


def test_wrong_target_and_missing_preview_refused(case):
    path = case[0]
    plan = preview(case)
    copy = path.parent / "copy.sqlite3"
    shutil.copy2(path, copy)
    with pytest.raises(ValueError, match="different library"):
        merge.execute_logical_game_merge(copy, path.parent / "merge_backups", plan,
                                         development_mode=True, confirmed=True)
    with pytest.raises(TypeError):
        execute(case, object())
    assert copy.read_bytes() == path.read_bytes()
    assert not (path.parent / "merge_backups").exists()


def test_fabricated_preview_does_not_authorize_unreviewed_preference(case):
    path = case[0]
    plan = preview(case)
    forged = replace(plan, preferred_version_id=case[4])
    before = path.read_bytes()
    with pytest.raises(ValueError, match="changed since merge review"):
        execute(case, forged)
    assert path.read_bytes() == before
    assert not (path.parent / "merge_backups").exists()


def test_same_count_attachment_change_blocks_before_backup(case):
    path, _, _, _, moving, _ = case
    PhysicalCollection(path).initialize()
    PhysicalCollection(path).set_copies(moving, "Sample Owner", 2)
    plan = preview(case)
    PhysicalCollection(path).set_copies(moving, "Sample Owner", 3)
    assert preview(case).dependencies == plan.dependencies
    before = path.read_bytes()
    with pytest.raises(ValueError, match="changed since merge review"):
        execute(case, plan)
    assert path.read_bytes() == before
    assert not (path.parent / "merge_backups").exists()


def test_duplicate_console_blocker_is_not_executable(case):
    path, lib, _, survivor, _, _ = case
    lib.add_version(survivor, "Wii", "Other Edition")
    plan = preview(case)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="unresolved preflight blockers"):
        execute(case, plan)
    assert path.read_bytes() == before
    assert not (path.parent / "merge_backups").exists()


def test_keep_separate_cannot_be_overridden(case):
    path, _, source, survivor, _, _ = case
    LibraryTitleEditor(path, path.parent / "other_backups", development_mode=True).keep_separate(
        source, survivor, reason="Different games", confirmed=True)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="unresolved preflight blockers"):
        execute(case)
    assert path.read_bytes() == before
    assert not (path.parent / "merge_backups").exists()


def test_failed_backup_validation_cannot_retire_source(case, monkeypatch):
    path = case[0]
    before = path.read_bytes()
    monkeypatch.setattr(version_transfer, "_state_token", lambda db: "incorrect")
    with pytest.raises(RuntimeError, match="backup does not match"):
        execute(case)
    assert path.read_bytes() == before
    assert not list((path.parent / "merge_backups").iterdir())


def test_failure_after_source_retirement_rolls_back_and_retains_good_backup(case, monkeypatch):
    path, _, source, _, _, _ = case
    before = _all_data(path)

    def fail(db, audit):
        assert db.execute("SELECT id FROM games WHERE id=?", (source,)).fetchone() is None
        raise RuntimeError("injected merge audit failure")

    monkeypatch.setattr(merge, "_record_audit", fail)
    with pytest.raises(RuntimeError, match="injected merge audit failure"):
        execute(case)
    assert _all_data(path) == before
    backups = list((path.parent / "merge_backups").iterdir())
    assert len(backups) == 1
    assert _all_data(backups[0]) == before


def test_unreviewed_attachment_mutation_rolls_back(case, monkeypatch):
    path, _, _, _, moving, _ = case
    PhysicalCollection(path).initialize()
    PhysicalCollection(path).set_copies(moving, "Sample Owner", 2)
    before = _all_data(path)
    original = merge._record_audit

    def mutate(db, audit):
        original(db, audit)
        db.execute("UPDATE physical_copies SET quantity=99")

    monkeypatch.setattr(merge, "_record_audit", mutate)
    with pytest.raises(RuntimeError, match="outside the reviewed operation"):
        execute(case)
    assert _all_data(path) == before


def test_successful_merge_cannot_be_replayed_or_merged_again(case):
    path, lib, _, survivor, _, preferred = case
    plan = preview(case)
    execute(case, plan)
    before = _all_data(path)
    with pytest.raises(ValueError, match="no longer exists"):
        execute(case, plan)
    assert _all_data(path) == before
    assert len(list((path.parent / "merge_backups").iterdir())) == 1
    new = lib.create_game("Sample Game", "GBA")
    next_plan = preview_logical_game_merge(path, new, survivor, preferred_version_id=preferred)
    assert "audit_history" in {b.code for b in next_plan.blockers}
