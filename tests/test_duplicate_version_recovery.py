"""Selective duplicate-consolidation recovery with synthetic libraries."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import shutil
import sqlite3

import pytest

from game_archive_manager.library import duplicate_version_recovery as recovery
from game_archive_manager.library import version_transfer
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from test_logical_game_merge_preview import case
from test_duplicate_version_merge import overlapping, review as merge_review, execute as merge
from test_version_transfer import _all_data


def review(case, result):
    return recovery.preview_duplicate_recovery(case[0], result.backup_path, result.audit_id)


def execute(case, plan, **flags):
    return recovery.execute_duplicate_recovery(case[0], case[0].parent / "recovery",
        plan, **{"confirmed": True, "development_mode": True, **flags})


@pytest.mark.parametrize("keep_source", [False, True])
def test_exact_inverse_preserves_retained_records(overlapping, keep_source):
    path, lib, source, survivor, moving, preferred, retained = overlapping
    keep, retire = (moving, retained) if keep_source else (retained, moving)
    PhysicalCollection(path).initialize()
    PhysicalCollection(path).set_copies(keep, "Owner", 2)
    DigitalArchive(path).initialize()
    DigitalArchive(path).mark_imported_verified(keep)
    other = lib.create_game("Other Quest", "DS")
    editor = LibraryTitleEditor(path, path.parent / "prior", development_mode=True)
    editor.add_source_alias(other, "Old Quest", confirmed=True)
    original = _all_data(path)
    result = merge(overlapping, merge_review(overlapping, preferred_version_id=keep,
                                            retained_choices=(("wii", keep),)))
    original_backup = Path(result.backup_path)
    raw_backup = original_backup.read_bytes()
    # Legitimate later changes to a retained version and an unrelated identity
    # must survive, even when that version changes its logical owner on recovery.
    PhysicalCollection(path).set_copies(keep, "Owner", 5)
    editor.rename_game(other, "Updated Quest", remember_old_title=False, confirmed=True)
    before = _all_data(path)
    raw = path.read_bytes()
    plan = review(overlapping, result)
    assert plan == review(overlapping, result)
    assert plan.restored_version_ids == (retire,)
    assert "No whole-database replacement" in plan.as_text()
    assert path.read_bytes() == raw
    assert not (path.parent / "recovery").exists()
    restored = execute(overlapping, plan)
    assert restored.restored_game_id == source and restored.survivor_game_id == survivor
    assert restored.restored_version_ids == (retire,)
    assert restored.merge_audit_id == result.audit_id
    assert original_backup.read_bytes() == raw_backup
    assert _all_data(Path(restored.backup_path)) == before
    after = _all_data(path)
    assert after[0] == before[0]
    for name in before[1]:
        if name not in {"games", "game_versions", "gam_editor_audit"}:
            assert before[1][name] == after[1][name]
    assert after[1]["game_versions"] == original[1]["game_versions"]
    assert {r for r in after[1]["games"] if r[0] in (source, survivor)} == {
        r for r in original[1]["games"] if r[0] in (source, survivor)}
    assert (other, "Updated Quest") in after[1]["games"]
    assert set(before[1]["gam_editor_audit"]) < set(after[1]["gam_editor_audit"])
    audit = next(r for r in after[1]["gam_editor_audit"] if r[0] == restored.audit_id)
    assert audit[1] == "recover_duplicate_version_merge"
    old, new = json.loads(audit[3]), json.loads(audit[4])
    assert old["merge_audit_id"] == new["merge_audit_id"] == result.audit_id
    assert old["restored_version_ids"] == new["restored_version_ids"] == [retire]
    assert old["pre_recovery_state_token"] == plan.state_token
    assert old["original_backup_filename"] == original_backup.name
    assert old["recovery_backup_filename"] == Path(restored.backup_path).name


def test_multiple_retirements_and_original_schema_without_extension(overlapping):
    path, lib, source, survivor, moving, preferred, retained = overlapping
    second = lib.add_version(source, "PS3")
    before = _all_data(path)
    result = merge(overlapping, merge_review(overlapping,
        retained_choices=(("wii", retained), ("ps3", preferred))))
    plan = review(overlapping, result)
    assert set(plan.restored_version_ids) == {moving, second}
    execute(overlapping, plan)
    after = _all_data(path)
    assert before[1]["games"] == after[1]["games"]
    assert before[1]["game_versions"] == after[1]["game_versions"]
    assert len(after[1]["gam_editor_audit"]) == 2


@pytest.mark.parametrize("flags", [{"confirmed": False}, {"confirmed": 1},
                                  {"development_mode": False}, {"development_mode": 1}])
def test_explicit_authorization(overlapping, flags):
    result = merge(overlapping)
    plan = review(overlapping, result)
    raw = overlapping[0].read_bytes()
    with pytest.raises(PermissionError):
        execute(overlapping, plan, **flags)
    assert overlapping[0].read_bytes() == raw
    assert not (overlapping[0].parent / "recovery").exists()


@pytest.mark.parametrize("kind", ["wrong_name", "tampered_backup", "missing", "same_file"])
def test_original_backup_guard(overlapping, kind):
    path = overlapping[0]
    result = merge(overlapping)
    backup = Path(result.backup_path)
    raw = path.read_bytes()
    if kind == "wrong_name":
        other = backup.with_name("other.sqlite3")
        shutil.copy2(backup, other)
        backup = other
    elif kind == "tampered_backup":
        with closing(sqlite3.connect(backup)) as db, db:
            db.execute("UPDATE games SET title='Changed backup' WHERE id=?", (overlapping[2],))
    elif kind == "missing":
        backup.unlink()
    else:
        backup = path
    with pytest.raises((ValueError, FileNotFoundError)):
        recovery.preview_duplicate_recovery(path, backup, result.audit_id)
    assert path.read_bytes() == raw


@pytest.mark.parametrize("kind", ["retired_ids", "choices", "preferred", "before_bool", "after_bool", "wrong_operation"])
def test_tampered_audit_refused(overlapping, kind):
    path = overlapping[0]
    result = merge(overlapping)
    with closing(sqlite3.connect(path)) as db, db:
        if kind == "wrong_operation":
            db.execute("UPDATE gam_editor_audit SET operation='merge_logical_games' WHERE id=?", (result.audit_id,))
        else:
            old_json, new_json = db.execute(
                "SELECT before_json,after_json FROM gam_editor_audit WHERE id=?", (result.audit_id,)).fetchone()
            old, new = json.loads(old_json), json.loads(new_json)
            if kind == "retired_ids":
                old["retired_version_ids"] = new["retired_version_ids"] = []
            elif kind == "choices":
                old["retained_choices"] = new["retained_choices"] = [["wii", "missing"]]
            elif kind == "preferred":
                old["preferred_version_id"] = new["preferred_version_id"] = overlapping[4]
            elif kind == "before_bool":
                old["game_versions"][0][4] = bool(old["game_versions"][0][4])
            else:
                new["game_versions"][0][4] = bool(new["game_versions"][0][4])
            db.execute("UPDATE gam_editor_audit SET before_json=?,after_json=? WHERE id=?",
                       (json.dumps(old), json.dumps(new), result.audit_id))
    raw = path.read_bytes()
    with pytest.raises(ValueError):
        review(overlapping, result)
    assert path.read_bytes() == raw


@pytest.mark.parametrize("kind", ["rename", "version", "retired_game", "retired_version",
                                  "competing_title", "schema", "prior_audit", "later_audit"])
def test_conflicting_later_evidence_blocks(overlapping, kind):
    path, lib, source, survivor, moving, preferred, retained = overlapping
    other = lib.create_game("Unrelated Quest", "DS")
    editor = LibraryTitleEditor(path, path.parent / "prior", development_mode=True)
    editor.add_source_alias(other, "Old Unrelated Quest", confirmed=True)
    result = merge(overlapping)
    if kind == "rename":
        editor.rename_game(survivor, "Changed Game", remember_old_title=False, confirmed=True)
    elif kind == "version":
        lib.add_version(survivor, "PSP")
    elif kind == "competing_title":
        lib.create_game("Sample Game", "GBA")
    else:
        with closing(sqlite3.connect(path)) as db, db:
            if kind == "retired_game":
                db.execute("INSERT INTO games VALUES (?,?)", (source, "Reused"))
            elif kind == "retired_version":
                db.execute("INSERT INTO game_versions VALUES (?,?,?,?,0)", (moving, other, "Wii", "Reused"))
            elif kind == "schema":
                db.execute("CREATE TABLE future_data (id TEXT)")
            elif kind == "prior_audit":
                db.execute("DELETE FROM gam_editor_audit WHERE id<>?", (result.audit_id,))
            else:
                db.execute("INSERT INTO gam_editor_audit VALUES (?,?,?,?,?,?)",
                           ("later", "example_edit", json.dumps([survivor]), "{}", "{}", "2099"))
    raw = path.read_bytes()
    with pytest.raises(ValueError):
        review(overlapping, result)
    assert path.read_bytes() == raw


def test_wrong_target_stale_review_and_no_replay(overlapping):
    path, lib, *_ = overlapping
    result = merge(overlapping)
    plan = review(overlapping, result)
    copy = path.parent / "copy.sqlite3"
    shutil.copy2(path, copy)
    with pytest.raises(ValueError, match="different library"):
        recovery.execute_duplicate_recovery(copy, path.parent / "recovery", plan,
                                            confirmed=True, development_mode=True)
    with pytest.raises(ValueError, match="changed since"):
        execute(overlapping, replace(plan, restored_version_ids=()))
    lib.create_game("Independent Quest", "GBA")
    with pytest.raises(ValueError, match="changed since"):
        execute(overlapping, plan)
    assert not (path.parent / "recovery").exists()
    execute(overlapping, review(overlapping, result))
    raw = path.read_bytes()
    with pytest.raises(ValueError):
        review(overlapping, result)
    assert path.read_bytes() == raw


def test_backup_failure_and_rollback(overlapping, monkeypatch):
    path = overlapping[0]
    result = merge(overlapping)
    plan = review(overlapping, result)
    before = _all_data(path)
    with monkeypatch.context() as m:
        m.setattr(version_transfer, "_state_token", lambda db: "bad")
        with pytest.raises(RuntimeError, match="backup does not match"):
            execute(overlapping, plan)
    assert _all_data(path) == before
    def fail(db, audit):
        assert db.execute("SELECT id FROM games WHERE id=?", (overlapping[2],)).fetchone()
        raise RuntimeError("injected duplicate recovery audit failure")
    monkeypatch.setattr(recovery, "_record_audit", fail)
    with pytest.raises(RuntimeError, match="injected duplicate recovery audit failure"):
        execute(overlapping, plan)
    assert _all_data(path) == before
    backups = list((path.parent / "recovery").iterdir())
    assert len(backups) == 1 and _all_data(backups[0]) == before


def test_unreviewed_mutation_rolls_back(overlapping, monkeypatch):
    path, lib, *_ = overlapping
    other = lib.create_game("Independent Quest", "DS")
    result = merge(overlapping)
    plan = review(overlapping, result)
    before = _all_data(path)
    original = recovery._record_audit
    def mutate(db, audit):
        original(db, audit)
        db.execute("UPDATE games SET title='Unexpected' WHERE id=?", (other,))
    monkeypatch.setattr(recovery, "_record_audit", mutate)
    with pytest.raises(RuntimeError, match="outside the reviewed operation"):
        execute(overlapping, plan)
    assert _all_data(path) == before
