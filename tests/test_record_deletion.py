"""Deletion tests use exclusively synthetic disposable library records."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import shutil
import sqlite3

import pytest

from game_archive_manager.library import record_deletion as deletion
from game_archive_manager.library import version_transfer
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from test_version_transfer import _all_data


@pytest.fixture
def case(tmp_path):
    path = tmp_path / "library.sqlite3"
    lib = LibraryDatabase(path)
    lib.initialize()
    game = lib.create_game("Sample Adventure", "PS2")
    preferred = lib.list_versions(game)[0]["id"]
    extra = lib.add_version(game, "Wii", "Special Edition")
    other = lib.create_game("Other Quest", "GBA")
    return path, lib, game, preferred, extra, other


def preview(case, **kwargs):
    return deletion.preview_record_deletion(case[0], case[2], **kwargs)


def execute(case, plan=None, **flags):
    return deletion.execute_record_deletion(
        case[0], case[0].parent / "backups", plan if plan is not None else preview(case),
        **{"confirmed": True, "development_mode": True, **flags})


def codes(plan):
    return {b.code for b in plan.blockers}


@pytest.mark.parametrize("kind", ["whole", "extra", "preferred"])
def test_exact_preview_and_confirmed_removal(case, kind):
    path, lib, game, preferred, extra, other = case
    other_version = lib.list_versions(other)[0]["id"]
    PhysicalCollection(path).initialize()
    PhysicalCollection(path).set_copies(other_version, "Other Owner", 2)
    DigitalArchive(path).initialize()
    DigitalArchive(path).mark_imported_verified(other_version)
    # Existing unrelated editor evidence must survive intact.
    LibraryTitleEditor(path, path.parent / "prior", development_mode=True).add_source_alias(
        other, "Other Label", confirmed=True)
    options = {} if kind == "whole" else (
        {"version_id": extra} if kind == "extra" else
        {"version_id": preferred, "replacement_preferred_version_id": extra})
    before = _all_data(path)
    raw = path.read_bytes()
    plan = preview(case, **options)
    assert plan.eligible_for_further_review, plan.as_text()
    assert plan == preview(case, **options)
    assert path.read_bytes() == raw
    assert not (path.parent / "backups").exists()
    assert "no files inspected" in plan.as_text()
    result = execute(case, plan)
    assert result.game_id == game
    assert result.game_removed == (kind == "whole")
    assert set(result.removed_version_ids) == (
        {preferred, extra} if kind == "whole" else {extra if kind == "extra" else preferred})
    backup = Path(result.backup_path)
    assert backup.name.startswith("master_library.pre_deletion.")
    assert _all_data(backup) == before
    after = _all_data(path)
    assert after[0] == before[0]
    for name in before[1]:
        if name not in {"games", "game_versions", "gam_editor_audit"}:
            assert before[1][name] == after[1][name]
    assert {r for r in after[1]["games"] if r[0] == game} == set(plan.remaining_games)
    assert {r for r in after[1]["game_versions"] if r[1] == game} == set(plan.remaining_versions)
    assert {r for r in after[1]["game_versions"] if r[1] == other} == {
        r for r in before[1]["game_versions"] if r[1] == other}
    assert set(before[1]["gam_editor_audit"]) < set(after[1]["gam_editor_audit"])
    audit = next(r for r in after[1]["gam_editor_audit"] if r[0] == result.audit_id)
    assert audit[1] == "delete_library_records" and json.loads(audit[2]) == [game]
    old, new = json.loads(audit[3]), json.loads(audit[4])
    assert old["pre_deletion_state_token"] == new["pre_deletion_state_token"] == plan.state_token
    assert old["backup_filename"] == backup.name
    assert tuple(map(tuple, old["games"])) == plan.original_games
    assert tuple(map(tuple, old["game_versions"])) == plan.original_versions
    assert tuple(map(tuple, new["games"])) == plan.remaining_games
    assert tuple(map(tuple, new["game_versions"])) == plan.remaining_versions
    assert list(backup.parent.iterdir()) == [backup]


def test_first_deletion_creates_reviewed_extension(case):
    before = _all_data(case[0])
    result = execute(case)
    assert _all_data(Path(result.backup_path)) == before
    after = _all_data(case[0])
    assert len(after[1]["gam_editor_audit"]) == 1
    assert all(r[0] != case[2] for r in after[1]["games"])


@pytest.mark.parametrize("options,code", [
    ({"version_id": "preferred"}, "preferred_required"),
    ({"version_id": "preferred", "replacement_preferred_version_id": "preferred"}, "preferred_required"),
    ({"version_id": "extra", "replacement_preferred_version_id": "preferred"}, "unexpected_preference"),
    ({"replacement_preferred_version_id": "extra"}, "unexpected_preference"),
])
def test_explicit_preference_rules(case, options, code):
    values = {"preferred": case[3], "extra": case[4]}
    plan = preview(case, **{k: values[v] for k, v in options.items()})
    assert code in codes(plan)
    before = case[0].read_bytes()
    with pytest.raises(ValueError, match="unresolved blockers"):
        execute(case, plan)
    assert case[0].read_bytes() == before
    assert not (case[0].parent / "backups").exists()


def test_last_version_requires_whole_game_and_wrong_owner_rejected(case):
    path, lib, _, preferred, _, other = case
    other_version = lib.list_versions(other)[0]["id"]
    plan = deletion.preview_record_deletion(path, other, version_id=other_version)
    assert "last_version" in codes(plan)
    with pytest.raises(ValueError, match="does not belong"):
        deletion.preview_record_deletion(path, other, version_id=preferred)


@pytest.mark.parametrize("kind", ["physical", "digital", "alias", "separate", "deferred", "audit"])
def test_history_on_selected_game_blocks_removal(case, kind):
    path, lib, game, preferred, extra, other = case
    editor = LibraryTitleEditor(path, path.parent / "prior", development_mode=True)
    if kind == "physical":
        PhysicalCollection(path).initialize()
        PhysicalCollection(path).set_copies(preferred, "Sample Owner", 1)
        code = "dependent_physical_copies"
    elif kind == "digital":
        DigitalArchive(path).initialize()
        DigitalArchive(path).mark_imported_verified(preferred)
        code = "dependent_digital_events"
    elif kind == "alias":
        editor.add_source_alias(game, "Old Label", confirmed=True)
        code = "dependent_game_title_aliases"
    elif kind == "separate":
        editor.keep_separate(game, other, reason="Different games", confirmed=True)
        code = "dependent_gam_editor_separate"
    elif kind == "deferred":
        editor.review_later((game, other), "similar_title", "example-signature", confirmed=True)
        code = "dependent_gam_editor_deferred_subjects"
    else:
        editor.rename_game(game, "Revised Adventure", remember_old_title=False, confirmed=True)
        code = "audit_history"
    raw = path.read_bytes()
    plan = preview(case, version_id=extra)
    assert code in codes(plan), plan.as_text()
    with pytest.raises(ValueError):
        execute(case, plan)
    assert path.read_bytes() == raw


def test_title_qualifier_context_and_unknown_schema_block(case):
    path, _, game, preferred, extra, _ = case
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE games SET title='Sample Adventure (Wii version)' WHERE id=?", (game,))
        db.execute("CREATE TABLE future_history (id TEXT)")
    assert {"title_context", "unknown_tables"} <= codes(preview(case, version_id=extra))


@pytest.mark.parametrize("flags", [{"confirmed": False}, {"confirmed": 1},
                                  {"development_mode": False}, {"development_mode": 1}])
def test_explicit_authorization_required(case, flags):
    raw = case[0].read_bytes()
    with pytest.raises(PermissionError):
        execute(case, **flags)
    assert case[0].read_bytes() == raw
    assert not (case[0].parent / "backups").exists()


def test_stale_review_wrong_target_and_forged_preview(case):
    path, lib, game, preferred, extra, other = case
    plan = preview(case, version_id=extra)
    forged = replace(plan, version_id=None)
    before = path.read_bytes()
    with pytest.raises(ValueError, match="changed since removal review"):
        execute(case, forged)
    copy = path.parent / "copy.sqlite3"
    shutil.copy2(path, copy)
    with pytest.raises(ValueError, match="different library"):
        deletion.execute_record_deletion(copy, path.parent / "backups", plan,
                                         confirmed=True, development_mode=True)
    assert path.read_bytes() == before
    lib.add_version(other, "PSP")
    with pytest.raises(ValueError, match="changed since removal review"):
        execute(case, plan)
    assert not (path.parent / "backups").exists()


def test_backup_validation_failure_and_rollback_after_removal(case, monkeypatch):
    path = case[0]
    plan = preview(case)
    before = _all_data(path)
    with monkeypatch.context() as m:
        m.setattr(version_transfer, "_state_token", lambda db: "bad")
        with pytest.raises(RuntimeError, match="backup does not match"):
            execute(case, plan)
    assert _all_data(path) == before
    assert not list((path.parent / "backups").iterdir())
    def fail(db, audit):
        assert db.execute("SELECT id FROM games WHERE id=?", (case[2],)).fetchone() is None
        raise RuntimeError("injected audit failure")
    monkeypatch.setattr(deletion, "_record_audit", fail)
    with pytest.raises(RuntimeError, match="injected audit failure"):
        execute(case, plan)
    assert _all_data(path) == before
    backups = list((path.parent / "backups").iterdir())
    assert len(backups) == 1 and _all_data(backups[0]) == before


def test_unreviewed_mutation_rolls_back(case, monkeypatch):
    path = case[0]
    before = _all_data(path)
    original = deletion._record_audit
    def mutate(db, audit):
        original(db, audit)
        db.execute("UPDATE games SET title='Unexpected' WHERE id=?", (case[5],))
    monkeypatch.setattr(deletion, "_record_audit", mutate)
    with pytest.raises(RuntimeError, match="outside the reviewed operation"):
        execute(case)
    assert _all_data(path) == before


def test_no_replay_or_further_deletion_of_same_identity(case):
    plan = preview(case, version_id=case[4])
    execute(case, plan)
    before = _all_data(case[0])
    with pytest.raises(ValueError):
        execute(case, plan)
    assert "audit_history" in codes(preview(case))
    assert _all_data(case[0]) == before
    assert len(list((case[0].parent / "backups").iterdir())) == 1
