"""Preserve distinct same-console editions and recover original ownership."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pytest

from game_archive_manager.library import logical_game_merge as merge
from game_archive_manager.library import logical_game_merge_recovery as recovery
from game_archive_manager.library.logical_game_merge_preview import (
    preview_distinct_edition_merge, preview_logical_game_merge,
)
from game_archive_manager.library.duplicate_version_merge import preview_duplicate_merge
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from game_archive_manager.library.grid_adapter import LibraryGridAdapter
from game_archive_manager.library.package_database import _resolve_member
from game_archive_manager.library import version_transfer
from test_logical_game_merge_preview import case
from test_version_transfer import _all_data


@pytest.fixture
def editions(case):
    path, lib, source, survivor, moving, preferred = case
    other_edition = lib.add_version(survivor, "Wii", "Collector's Edition")
    return (*case, other_edition)


def review(case, **kwargs):
    path, _, source, survivor, _, preferred, _ = case
    return preview_distinct_edition_merge(path, source, survivor,
        **{"preferred_version_id": preferred, **kwargs})


def execute(case, plan=None, **flags):
    return merge.execute_distinct_edition_merge(case[0], case[0].parent / "merge_backups",
        plan if plan is not None else review(case),
        **{"confirmed": True, "development_mode": True, **flags})


def undo_review(case, result):
    return recovery.preview_distinct_edition_recovery(case[0], result.backup_path, result.audit_id)


def undo(case, plan, **flags):
    return recovery.execute_distinct_edition_recovery(case[0], case[0].parent / "recovery_backups",
        plan, **{"confirmed": True, "development_mode": True, **flags})


def codes(plan):
    return {b.code for b in plan.blockers}


@pytest.mark.parametrize("preferred_index", [4, 5, 6])
def test_preservation_and_exact_inverse(editions, preferred_index):
    path, lib, source, survivor, moving, preferred, other_edition = editions
    chosen = editions[preferred_index]
    PhysicalCollection(path).initialize()
    DigitalArchive(path).initialize()
    for index, vid in enumerate((moving, other_edition)):
        PhysicalCollection(path).set_copies(vid, "Owner", index + 1)
        DigitalArchive(path).mark_imported_verified(vid)
    unrelated = lib.create_game("Unrelated Quest", "DS")
    editor = LibraryTitleEditor(path, path.parent / "prior", development_mode=True)
    editor.add_source_alias(unrelated, "Former Quest", confirmed=True)
    original = _all_data(path)
    raw = path.read_bytes()
    plan = review(editions, preferred_version_id=chosen)
    assert plan.eligible_for_further_review, plan.as_text()
    assert plan == review(editions, preferred_version_id=chosen)
    assert "Every original version ID" in plan.as_text()
    assert "explicit version review" in plan.as_text()
    assert path.read_bytes() == raw and not (path.parent / "merge_backups").exists()
    assert not preview_logical_game_merge(path, source, survivor,
                                          preferred_version_id=chosen).eligible_for_further_review
    assert not preview_duplicate_merge(path, source, survivor, preferred_version_id=chosen,
                  retained_choices=(("wii", moving),)).eligible_for_further_review
    with pytest.raises(TypeError):
        merge.execute_logical_game_merge(path, path.parent / "merge_backups", plan,
                                         confirmed=True, development_mode=True)
    result = execute(editions, plan)
    backup = Path(result.backup_path)
    backup_bytes = backup.read_bytes()
    assert _all_data(backup) == original
    assert result.retired_game_id == source and result.survivor_game_id == survivor
    assert set(result.retained_version_ids) == {r[0] for r in original[1]["game_versions"] if r[1] in (source, survivor)}
    after = _all_data(path)
    assert {r[0] for r in after[1]["game_versions"]} == {r[0] for r in original[1]["game_versions"]}
    for table in original[1]:
        if table not in {"games", "game_versions", "gam_editor_audit"}:
            assert after[1][table] == original[1][table]
    versions = {v["id"]: v for v in lib.list_versions(survivor)}
    assert versions[moving]["edition"] == "Special Edition"
    assert versions[other_edition]["edition"] == "Collector's Edition"
    assert [v["id"] for v in versions.values() if v["is_preferred"]] == [chosen]
    grid = next(g for g in LibraryGridAdapter(path).load() if g["id"] == survivor)
    assert {v["id"] for v in grid["versions"]} == set(result.retained_version_ids)
    assert {v["edition"] for v in grid["versions"] if v["platform"] == "Wii"} == {
        "Special Edition", "Collector's Edition"}
    # Existing package matching must not use preferred status to guess an edition.
    with closing(sqlite3.connect(path)) as db:
        member = _resolve_member(db, SimpleNamespace(name="Test Bundle", platform="Wii"),
                                 "Sample Game", 1)
        assert member.action == "manual_review" and member.game_id == survivor
    audit = next(r for r in after[1]["gam_editor_audit"] if r[0] == result.audit_id)
    assert audit[1] == "merge_distinct_editions"
    assert json.loads(audit[2]) == [source, survivor]
    old, new = json.loads(audit[3]), json.loads(audit[4])
    assert {r[0] for r in old["game_versions"]} == {r[0] for r in new["game_versions"]}
    # Later stable-version attachment updates and independent edits remain.
    PhysicalCollection(path).set_copies(moving, "Owner", 7)
    editor.rename_game(unrelated, "Updated Quest", remember_old_title=False, confirmed=True)
    before_undo = _all_data(path)
    raw = path.read_bytes()
    recovery_plan = undo_review(editions, result)
    assert recovery_plan == undo_review(editions, result)
    assert path.read_bytes() == raw
    assert "DISTINCT-EDITION MERGE RECOVERY" in recovery_plan.as_text()
    with pytest.raises(ValueError):
        recovery.preview_merge_recovery(path, result.backup_path, result.audit_id)
    with pytest.raises(TypeError):
        recovery.execute_merge_recovery(path, path.parent / "recovery_backups", recovery_plan,
                                        confirmed=True, development_mode=True)
    restored = undo(editions, recovery_plan)
    assert restored.restored_game_id == source and restored.merge_audit_id == result.audit_id
    assert _all_data(Path(restored.backup_path)) == before_undo
    assert backup.read_bytes() == backup_bytes
    final = _all_data(path)
    assert final[1]["game_versions"] == original[1]["game_versions"]
    assert {r for r in final[1]["games"] if r[0] in (source, survivor)} == {
        r for r in original[1]["games"] if r[0] in (source, survivor)}
    assert (unrelated, "Updated Quest") in final[1]["games"]
    for table in before_undo[1]:
        if table not in {"games", "game_versions", "gam_editor_audit"}:
            assert final[1][table] == before_undo[1][table]
    inverse = next(r for r in final[1]["gam_editor_audit"] if r[0] == restored.audit_id)
    assert inverse[1] == "recover_distinct_edition_merge"
    assert json.loads(inverse[3])["merge_audit_id"] == result.audit_id
    with pytest.raises(ValueError):
        undo_review(editions, result)


@pytest.mark.parametrize("edition,blocker", [
    ("", "unspecified_edition"), ("   ", "unspecified_edition"),
    (" special  EDITION ", "duplicate_edition"), ("Special Edition", "duplicate_edition"),
])
def test_ambiguous_or_matching_edition_is_blocked(editions, edition, blocker):
    with closing(sqlite3.connect(editions[0])) as db, db:
        db.execute("UPDATE game_versions SET edition=? WHERE id=?", (edition, editions[6]))
    plan = review(editions)
    assert blocker in codes(plan)
    raw = editions[0].read_bytes()
    with pytest.raises(ValueError, match="unresolved preflight blockers"):
        execute(editions, plan)
    assert editions[0].read_bytes() == raw


def test_multiple_named_editions_and_no_extension(editions):
    path, lib, source, survivor, moving, preferred, other_edition = editions
    third = lib.add_version(source, " wII ", "Deluxe Edition")
    original = _all_data(path)
    plan = review(editions)
    assert plan.eligible_for_further_review, plan.as_text()
    result = execute(editions, plan)
    assert third in result.retained_version_ids
    undo(editions, undo_review(editions, result))
    final = _all_data(path)
    assert final[1]["games"] == original[1]["games"]
    assert final[1]["game_versions"] == original[1]["game_versions"]
    assert len(final[1]["gam_editor_audit"]) == 2


def test_no_overlap_or_within_game_only_overlap(case):
    path, lib, source, survivor, moving, preferred = case
    assert "no_edition_overlap" in codes(preview_distinct_edition_merge(
        path, source, survivor, preferred_version_id=preferred))
    lib.add_version(source, "Wii", "Deluxe Edition")
    assert "within_game_overlap" in codes(preview_distinct_edition_merge(
        path, source, survivor, preferred_version_id=preferred))


def test_original_blockers_and_explicit_preference(editions):
    path, lib, source, survivor, _, _, _ = editions
    assert "preferred_required" in codes(review(editions, preferred_version_id=None))
    lib.create_game("Sample Game", "GBA")
    editor = LibraryTitleEditor(path, path.parent / "prior", development_mode=True)
    editor.keep_separate(source, survivor, reason="Distinct games", confirmed=True)
    assert {"competing_title", "keep_separate", "audit_history"} <= codes(review(editions))


@pytest.mark.parametrize("flags", [{"confirmed": False}, {"confirmed": 1},
                                  {"development_mode": False}, {"development_mode": 1}])
def test_authorization_required_for_both_operations(editions, flags):
    raw = editions[0].read_bytes()
    with pytest.raises(PermissionError):
        execute(editions, **flags)
    assert editions[0].read_bytes() == raw
    result = execute(editions)
    plan = undo_review(editions, result)
    raw = editions[0].read_bytes()
    with pytest.raises(PermissionError):
        undo(editions, plan, **flags)
    assert editions[0].read_bytes() == raw
    assert not (editions[0].parent / "recovery_backups").exists()


def test_stale_reviews_and_ordinary_plan_refusal(editions):
    path, lib, source, survivor, _, preferred, _ = editions
    plan = review(editions)
    ordinary = preview_logical_game_merge(path, source, survivor, preferred_version_id=preferred)
    with pytest.raises(TypeError):
        execute(editions, ordinary)
    lib.create_game("Independent Quest", "DS")
    with pytest.raises(ValueError, match="changed since merge review"):
        execute(editions, plan)
    assert not (path.parent / "merge_backups").exists()
    result = execute(editions)
    plan = undo_review(editions, result)
    lib.create_game("Another Quest", "GBA")
    with pytest.raises(ValueError, match="changed since recovery review"):
        undo(editions, plan)
    assert not (path.parent / "recovery_backups").exists()
    undo(editions, undo_review(editions, result))


@pytest.mark.parametrize("kind", ["before_bool", "after_bool", "wrong_operation", "tampered_backup", "renamed"])
def test_recovery_refuses_altered_evidence(editions, kind):
    path = editions[0]
    result = execute(editions)
    if kind == "tampered_backup":
        with closing(sqlite3.connect(result.backup_path)) as db, db:
            db.execute("UPDATE games SET title='Tampered' WHERE id=?", (editions[2],))
    elif kind == "renamed":
        LibraryTitleEditor(path, path.parent / "prior", development_mode=True).rename_game(
            editions[3], "Changed title", remember_old_title=False, confirmed=True)
    else:
        with closing(sqlite3.connect(path)) as db, db:
            if kind == "wrong_operation":
                db.execute("UPDATE gam_editor_audit SET operation='merge_logical_games' WHERE id=?", (result.audit_id,))
            else:
                column = "before_json" if kind == "before_bool" else "after_json"
                value = json.loads(db.execute(f"SELECT {column} FROM gam_editor_audit WHERE id=?", (result.audit_id,)).fetchone()[0])
                value["game_versions"][0][4] = bool(value["game_versions"][0][4])
                db.execute(f"UPDATE gam_editor_audit SET {column}=? WHERE id=?",
                           (json.dumps(value), result.audit_id))
    raw = path.read_bytes()
    with pytest.raises(ValueError):
        undo_review(editions, result)
    assert path.read_bytes() == raw


def test_atomic_rollback_of_both_operations(editions, monkeypatch):
    path = editions[0]
    before = _all_data(path)
    def fail(db, audit):
        raise RuntimeError("Injected audit failure")
    with monkeypatch.context() as m:
        m.setattr(merge, "_record_audit", fail)
        with pytest.raises(RuntimeError, match="Injected audit failure"):
            execute(editions)
    assert _all_data(path) == before
    result = execute(editions)
    before = _all_data(path)
    with monkeypatch.context() as m:
        m.setattr(recovery, "_record_audit", fail)
        with pytest.raises(RuntimeError, match="Injected audit failure"):
            undo(editions, undo_review(editions, result))
    assert _all_data(path) == before
