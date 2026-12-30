"""Recovery only operates on synthetic development libraries."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import shutil
import sqlite3

import pytest

from game_archive_manager.library import logical_game_merge_recovery as recovery
from game_archive_manager.library import version_transfer
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from test_logical_game_merge_preview import case, preview
from test_logical_game_merge import execute as merge
from test_version_transfer import _all_data, _rows


@pytest.fixture
def merged(case):
    path, lib, source, survivor, moving, preferred = case
    PhysicalCollection(path).initialize()
    PhysicalCollection(path).set_copies(moving, "Sample Owner", 2)
    DigitalArchive(path).initialize()
    DigitalArchive(path).mark_imported_verified(moving)
    other = lib.create_game("Other Game", "GBA")
    other_version = lib.list_versions(other)[0]["id"]
    LibraryTitleEditor(path, path.parent / "other_backups", development_mode=True).add_source_alias(
        other, "Old Other Label", confirmed=True)
    before = _all_data(path)
    result = merge(case, preview(case, preferred_version_id=moving))
    return case, result, before, other, other_version


def review(merged):
    case, result, *_ = merged
    return recovery.preview_merge_recovery(case[0], result.backup_path, result.audit_id)


def execute(merged, plan=None, **flags):
    path = merged[0][0]
    return recovery.execute_merge_recovery(path, path.parent / "recovery_backups",
        plan if plan is not None else review(merged),
        **{"confirmed": True, "development_mode": True, **flags})


def test_read_only_review_and_exact_inverse_preserves_later_unrelated_edits(merged):
    case, result, original, other, other_version = merged
    path, lib, source, survivor, moving, preferred = case
    editor = LibraryTitleEditor(path, path.parent / "other_backups", development_mode=True)
    editor.rename_game(other, "Revised Other Game", confirmed=True)
    PhysicalCollection(path).set_copies(other_version, "Other Owner", 3)
    PhysicalCollection(path).set_copies(moving, "Sample Owner", 4)
    before = _all_data(path)
    backup_bytes = Path(result.backup_path).read_bytes()
    working_bytes = path.read_bytes()
    plan = review(merged)
    assert path.read_bytes() == working_bytes
    assert Path(result.backup_path).read_bytes() == backup_bytes
    assert plan.retired_game_id == source and plan.survivor_game_id == survivor
    assert "No whole-database replacement" in plan.as_text()
    restored = execute(merged, plan)
    assert restored.restored_game_id == source
    assert restored.merge_audit_id == result.audit_id
    assert _all_data(Path(restored.backup_path)) == before
    assert Path(restored.backup_path).name.startswith("master_library.pre_recovery.")
    after = _all_data(path)
    assert after[0] == before[0]
    assert {r for r in after[1]["games"] if r[0] in (source, survivor)} == {
        r for r in original[1]["games"] if r[0] in (source, survivor)}
    assert after[1]["game_versions"] == original[1]["game_versions"]
    assert (other, "Revised Other Game") in after[1]["games"]
    for name in before[1]:
        if name not in {"games", "game_versions", "gam_editor_audit"}:
            assert after[1][name] == before[1][name]
    assert set(before[1]["gam_editor_audit"]) < set(after[1]["gam_editor_audit"])
    new_audit = next(r for r in after[1]["gam_editor_audit"] if r[0] == restored.audit_id)
    assert new_audit[1] == "recover_logical_game_merge"
    assert json.loads(new_audit[3])["merge_audit_id"] == result.audit_id
    assert Path(result.backup_path).read_bytes() == backup_bytes


def test_recovery_when_original_backup_had_no_editor_extension(case):
    path = case[0]
    before = _all_data(path)
    result = merge(case)
    plan = recovery.preview_merge_recovery(path, result.backup_path, result.audit_id)
    restored = recovery.execute_merge_recovery(path, path.parent / "recover", plan,
        confirmed=True, development_mode=True)
    after = _all_data(path)
    assert after[1]["games"] == before[1]["games"]
    assert after[1]["game_versions"] == before[1]["game_versions"]
    assert len(after[1]["gam_editor_audit"]) == 2


@pytest.mark.parametrize("flags", [{"confirmed": False}, {"confirmed": 1},
                                   {"development_mode": False}, {"development_mode": 1}])
def test_explicit_authorization_required(merged, flags):
    path = merged[0][0]
    before = path.read_bytes()
    with pytest.raises(PermissionError):
        execute(merged, **flags)
    assert path.read_bytes() == before
    assert not (path.parent / "recovery_backups").exists()


@pytest.mark.parametrize("kind", ["wrong_token", "changed_audit", "wrong_backup_name",
                                   "missing_backup", "same_file"])
def test_backup_and_audit_must_match(merged, kind):
    case, result, *_ = merged
    path = case[0]
    backup = Path(result.backup_path)
    if kind == "wrong_token":
        with closing(sqlite3.connect(backup)) as db, db:
            db.execute("UPDATE physical_copies SET quantity=99")
    elif kind == "changed_audit":
        with closing(sqlite3.connect(path)) as db, db:
            row = db.execute("SELECT before_json FROM gam_editor_audit WHERE id=?", (result.audit_id,)).fetchone()
            payload = json.loads(row[0])
            payload["game_versions"][0][1] = "wrong"
            db.execute("UPDATE gam_editor_audit SET before_json=? WHERE id=?", (json.dumps(payload), result.audit_id))
    elif kind == "wrong_backup_name":
        other = backup.parent / "other.sqlite3"
        shutil.copy2(backup, other)
        backup = other
    elif kind == "missing_backup":
        backup = backup.parent / "missing.sqlite3"
    else:
        backup = path
    old = path.read_bytes()
    with pytest.raises((ValueError, FileNotFoundError)):
        recovery.preview_merge_recovery(path, backup, result.audit_id)
    assert path.read_bytes() == old


@pytest.mark.parametrize("kind", ["rename", "new_version", "alias", "competing_title", "schema", "retired_id"])
def test_later_conflicts_block_recovery(merged, kind):
    case, result, *_ = merged
    path, lib, source, survivor, moving, preferred = case
    if kind == "rename":
        LibraryTitleEditor(path, path.parent / "other_backups", development_mode=True).rename_game(
            survivor, "New Name", confirmed=True)
    elif kind == "new_version":
        lib.add_version(survivor, "PSP")
    elif kind == "alias":
        LibraryTitleEditor(path, path.parent / "other_backups", development_mode=True).add_source_alias(
            survivor, "New Label", platform="Wii", confirmed=True)
    elif kind == "competing_title":
        lib.create_game("Sample Game", "PSP")
    elif kind == "schema":
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE future_table (id TEXT)")
    else:
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO games VALUES (?,?)", (source, "Reused ID"))
    old = path.read_bytes()
    with pytest.raises(ValueError):
        review(merged)
    assert path.read_bytes() == old


def test_stale_review_and_wrong_target_refused(merged):
    case, _, _, other, other_version = merged
    path = case[0]
    plan = review(merged)
    PhysicalCollection(path).set_copies(other_version, "Other Owner", 2)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="changed since recovery review"):
        execute(merged, plan)
    copy = path.parent / "other.sqlite3"
    shutil.copy2(path, copy)
    with pytest.raises(ValueError, match="different library"):
        recovery.execute_merge_recovery(copy, path.parent / "recovery_backups", plan,
                                        confirmed=True, development_mode=True)
    assert path.read_bytes() == before
    assert not (path.parent / "recovery_backups").exists()


def test_backup_failure_and_rollback(merged, monkeypatch):
    path = merged[0][0]
    plan = review(merged)
    before = _all_data(path)
    with monkeypatch.context() as m:
        m.setattr(version_transfer, "_state_token", lambda db: "bad")
        with pytest.raises(RuntimeError, match="backup does not match"):
            execute(merged, plan)
    assert _all_data(path) == before
    assert not list((path.parent / "recovery_backups").iterdir())

    def fail(db, audit):
        assert db.execute("SELECT id FROM games WHERE id=?", (plan.retired_game_id,)).fetchone()
        raise RuntimeError("injected recovery failure")
    monkeypatch.setattr(recovery, "_record_audit", fail)
    with pytest.raises(RuntimeError, match="injected recovery failure"):
        execute(merged, plan)
    assert _all_data(path) == before
    backups = list((path.parent / "recovery_backups").iterdir())
    assert len(backups) == 1 and _all_data(backups[0]) == before


def test_unreviewed_attachment_mutation_rolls_back(merged, monkeypatch):
    path = merged[0][0]
    before = _all_data(path)
    original = recovery._record_audit
    def mutate(db, audit):
        original(db, audit)
        db.execute("UPDATE physical_copies SET quantity=99")
    monkeypatch.setattr(recovery, "_record_audit", mutate)
    with pytest.raises(RuntimeError, match="outside the reviewed operation"):
        execute(merged)
    assert _all_data(path) == before


def test_recovery_cannot_be_replayed(merged):
    plan = review(merged)
    execute(merged, plan)
    path = merged[0][0]
    old = path.read_bytes()
    with pytest.raises(ValueError):
        execute(merged, plan)
    assert path.read_bytes() == old
    assert len(list((path.parent / "recovery_backups").iterdir())) == 1
