"""Selective restoration tests use synthetic disposable libraries only."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import shutil
import sqlite3

import pytest

from game_archive_manager.library import record_restoration as restore
from game_archive_manager.library import version_transfer
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from test_record_deletion import case, preview, execute as delete
from test_version_transfer import _all_data


def review(case, result):
    return restore.preview_record_restoration(case[0], result.backup_path, result.audit_id)


def execute(case, plan, **flags):
    return restore.execute_record_restoration(case[0], case[0].parent / "recovery_backups",
                                               plan, **{"confirmed": True, "development_mode": True, **flags})


@pytest.mark.parametrize("kind", ["whole", "nonpreferred", "preferred"])
def test_exact_inverse_preserves_unrelated_changes(case, kind):
    path, lib, gid, preferred, extra, other = case
    other_version = lib.list_versions(other)[0]["id"]
    physical = PhysicalCollection(path)
    physical.initialize()
    physical.set_copies(other_version, "Other Owner", 1)
    digital = DigitalArchive(path)
    digital.initialize()
    editor = LibraryTitleEditor(path, path.parent / "prior", development_mode=True)
    editor.add_source_alias(other, "Former Quest", confirmed=True)
    options = {} if kind == "whole" else (
        {"version_id": extra} if kind == "nonpreferred" else
        {"version_id": preferred, "replacement_preferred_version_id": extra})
    original = _all_data(path)
    removal = delete(case, preview(case, **options))
    backup = Path(removal.backup_path)
    original_backup_bytes = backup.read_bytes()
    assert _all_data(backup) == original
    editor.rename_game(other, "Updated Other Quest", remember_old_title=False, confirmed=True)
    physical.set_copies(other_version, "Other Owner", 3)
    digital.mark_imported_verified(other_version)
    lib.add_version(other, "DS")
    before = _all_data(path)
    raw = path.read_bytes()
    plan = review(case, removal)
    assert plan == review(case, removal)
    assert set(plan.restored_version_ids) == set(removal.removed_version_ids)
    assert "No whole-database replacement" in plan.as_text()
    assert "No game files inspected or restored" in plan.as_text()
    assert path.read_bytes() == raw
    assert backup.read_bytes() == original_backup_bytes
    assert not (path.parent / "recovery_backups").exists()
    result = execute(case, plan)
    assert result.game_id == gid
    assert result.game_restored == (kind == "whole")
    assert set(result.restored_version_ids) == set(removal.removed_version_ids)
    assert result.deletion_audit_id == removal.audit_id
    assert _all_data(Path(result.backup_path)) == before
    assert backup.read_bytes() == original_backup_bytes
    after = _all_data(path)
    assert after[0] == before[0]
    for name in before[1]:
        if name not in {"games", "game_versions", "gam_editor_audit"}:
            assert after[1][name] == before[1][name]
    assert {r for r in after[1]["games"] if r[0] == gid} == {
        r for r in original[1]["games"] if r[0] == gid}
    assert {r for r in after[1]["game_versions"] if r[1] == gid} == {
        r for r in original[1]["game_versions"] if r[1] == gid}
    assert {r for r in after[1]["game_versions"] if r[1] != gid} == {
        r for r in before[1]["game_versions"] if r[1] != gid}
    assert {r for r in after[1]["games"] if r[0] != gid} == {
        r for r in before[1]["games"] if r[0] != gid}
    assert set(before[1]["gam_editor_audit"]) < set(after[1]["gam_editor_audit"])
    audit = next(r for r in after[1]["gam_editor_audit"] if r[0] == result.audit_id)
    old, new = json.loads(audit[3]), json.loads(audit[4])
    assert audit[1] == "restore_library_records" and json.loads(audit[2]) == [gid]
    assert old["deletion_audit_id"] == new["deletion_audit_id"] == removal.audit_id
    assert old["original_backup_filename"] == backup.name
    assert old["recovery_backup_filename"] == Path(result.backup_path).name
    assert old["pre_recovery_state_token"] == plan.state_token
    assert tuple(map(tuple, old["game_versions"])) == plan.remaining_versions
    assert tuple(map(tuple, new["game_versions"])) == plan.original_versions
    with pytest.raises(ValueError):
        review(case, removal)


def test_first_deletion_and_existing_competing_title(case):
    path, lib, gid, *_ = case
    duplicate = lib.create_game("Sample Adventure", "PSP")
    before = _all_data(path)
    removal = delete(case)
    result = execute(case, review(case, removal))
    assert result.game_restored
    after = _all_data(path)
    assert after[1]["games"] == before[1]["games"]
    assert after[1]["game_versions"] == before[1]["game_versions"]
    assert len(after[1]["gam_editor_audit"]) == 2
    assert any(r[0] == duplicate for r in after[1]["games"])


@pytest.mark.parametrize("kind", ["game_id", "version_id", "title", "schema", "audit", "survivor"])
def test_conflicts_block_restoration(case, kind):
    path, lib, gid, preferred, extra, other = case
    partial = kind in {"audit", "survivor"}
    removal = delete(case, preview(case, version_id=extra) if partial else None)
    if kind == "title":
        lib.create_game("Sample Adventure", "PSP")
    elif kind == "audit":
        LibraryTitleEditor(path, path.parent / "prior", development_mode=True).rename_game(
            gid, "Renamed Adventure", remember_old_title=False, confirmed=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE games SET title='Sample Adventure' WHERE id=?", (gid,))
    elif kind == "survivor":
        lib.add_version(gid, "Xbox")
    else:
        with closing(sqlite3.connect(path)) as db, db:
            if kind == "game_id":
                db.execute("INSERT INTO games VALUES (?,?)", (gid, "Reused"))
            elif kind == "version_id":
                db.execute("INSERT INTO game_versions VALUES (?,?,?,?,?)",
                           (preferred, other, "PS2", "", 0))
            else:
                db.execute("CREATE TABLE future_schema (id TEXT)")
    before = _all_data(path)
    with pytest.raises(ValueError):
        review(case, removal)
    assert _all_data(path) == before
    assert not (path.parent / "recovery_backups").exists()


def test_new_related_history_blocks_partial_restoration(case):
    path, _, _, preferred, extra, _ = case
    physical = PhysicalCollection(path)
    physical.initialize()
    removal = delete(case, preview(case, version_id=extra))
    physical.set_copies(preferred, "New Owner", 1)
    with pytest.raises(ValueError, match="New physical_copies history"):
        review(case, removal)


def test_new_competing_alias_blocks_restoration(case):
    path, _, _, _, _, other = case
    editor = LibraryTitleEditor(path, path.parent / "prior", development_mode=True)
    editor.add_source_alias(other, "Old Quest", confirmed=True)
    removal = delete(case)
    editor.add_source_alias(other, "Sample Adventure", confirmed=True)
    with pytest.raises(ValueError, match="New competing canonical or alias"):
        review(case, removal)


@pytest.mark.parametrize("kind", ["wrong_backup", "backup_changed", "audit_changed", "audit_missing"])
def test_invalid_recovery_evidence(case, kind):
    path, _, gid, *_ = case
    removal = delete(case)
    backup = Path(removal.backup_path)
    if kind == "wrong_backup":
        copy = backup.with_name("master_library.pre_deletion." + "a" * 32 + ".sqlite3")
        shutil.copy2(backup, copy)
        with pytest.raises(ValueError, match="mismatched"):
            restore.preview_record_restoration(path, copy, removal.audit_id)
        return
    if kind == "backup_changed":
        with closing(sqlite3.connect(backup)) as db, db:
            db.execute("UPDATE games SET title='Changed' WHERE id=?", (gid,))
    else:
        with closing(sqlite3.connect(path)) as db, db:
            if kind == "audit_missing":
                db.execute("DELETE FROM gam_editor_audit WHERE id=?", (removal.audit_id,))
            else:
                old = json.loads(db.execute("SELECT before_json FROM gam_editor_audit WHERE id=?",
                                            (removal.audit_id,)).fetchone()[0])
                old["game_versions"][0][3] = "Forged Edition"
                db.execute("UPDATE gam_editor_audit SET before_json=? WHERE id=?",
                           (json.dumps(old), removal.audit_id))
    before = path.read_bytes()
    with pytest.raises(ValueError):
        review(case, removal)
    assert path.read_bytes() == before


@pytest.mark.parametrize("flags", [{"confirmed": False}, {"confirmed": 1},
                                  {"development_mode": False}, {"development_mode": 1}])
def test_explicit_authorization(case, flags):
    removal = delete(case)
    plan = review(case, removal)
    raw = case[0].read_bytes()
    with pytest.raises(PermissionError):
        execute(case, plan, **flags)
    assert case[0].read_bytes() == raw
    assert not (case[0].parent / "recovery_backups").exists()


def test_stale_and_forged_preview_wrong_target(case):
    path, lib, _, _, _, other = case
    removal = delete(case)
    plan = review(case, removal)
    before = _all_data(path)
    with pytest.raises(ValueError, match="changed since restoration review"):
        execute(case, replace(plan, original_versions=()))
    copy = path.parent / "copy.sqlite3"
    shutil.copy2(path, copy)
    with pytest.raises(ValueError, match="different library"):
        restore.execute_record_restoration(copy, path.parent / "recovery_backups", plan,
                                           confirmed=True, development_mode=True)
    assert _all_data(path) == before
    lib.add_version(other, "DS")
    with pytest.raises(ValueError, match="changed since restoration review"):
        execute(case, plan)
    assert not (path.parent / "recovery_backups").exists()


def test_backup_failure_and_rollback(case, monkeypatch):
    path, _, gid, *_ = case
    removal = delete(case)
    plan = review(case, removal)
    before = _all_data(path)
    original = Path(removal.backup_path).read_bytes()
    with monkeypatch.context() as m:
        m.setattr(version_transfer, "_state_token", lambda db: "bad")
        with pytest.raises(RuntimeError, match="backup does not match"):
            execute(case, plan)
    assert _all_data(path) == before
    assert not list((path.parent / "recovery_backups").iterdir())
    def fail(db, audit):
        assert db.execute("SELECT id FROM games WHERE id=?", (gid,)).fetchone() == (gid,)
        raise RuntimeError("injected restoration audit failure")
    monkeypatch.setattr(restore, "_record_audit", fail)
    with pytest.raises(RuntimeError, match="injected restoration audit failure"):
        execute(case, plan)
    assert _all_data(path) == before
    assert Path(removal.backup_path).read_bytes() == original
    backups = list((path.parent / "recovery_backups").iterdir())
    assert len(backups) == 1 and _all_data(backups[0]) == before


def test_unreviewed_change_rolls_back(case, monkeypatch):
    path, _, _, _, _, other = case
    removal = delete(case)
    plan = review(case, removal)
    before = _all_data(path)
    original = restore._record_audit
    def mutate(db, audit):
        original(db, audit)
        db.execute("UPDATE games SET title='Unexpected' WHERE id=?", (other,))
    monkeypatch.setattr(restore, "_record_audit", mutate)
    with pytest.raises(RuntimeError, match="outside the reviewed operation"):
        execute(case, plan)
    assert _all_data(path) == before


@pytest.mark.parametrize("field", ["before_json", "after_json"])
def test_boolean_preference_audit_is_not_exact_integer_evidence(case, field):
    path, _, _, _, extra, _ = case
    removal = delete(case, preview(case, version_id=extra))
    with closing(sqlite3.connect(path)) as db, db:
        payload = json.loads(db.execute(
            f"SELECT {field} FROM gam_editor_audit WHERE id=?", (removal.audit_id,)).fetchone()[0])
        payload["game_versions"][0][4] = bool(payload["game_versions"][0][4])
        db.execute(f"UPDATE gam_editor_audit SET {field}=? WHERE id=?",
                   (json.dumps(payload), removal.audit_id))
    raw = path.read_bytes()
    with pytest.raises(ValueError, match="audit rows do not match"):
        review(case, removal)
    assert path.read_bytes() == raw


def test_prior_audit_evidence_cannot_be_removed(case):
    path, _, _, _, _, other = case
    editor = LibraryTitleEditor(path, path.parent / "prior", development_mode=True)
    editor.add_source_alias(other, "Old Other Quest", confirmed=True)
    removal = delete(case)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DELETE FROM gam_editor_audit WHERE id<>?", (removal.audit_id,))
    with pytest.raises(ValueError, match="Prior audit evidence"):
        review(case, removal)
