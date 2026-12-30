"""Explicit duplicate-version reconciliation with synthetic libraries only."""
from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3

import pytest

from game_archive_manager.library import duplicate_version_merge as duplicate
from game_archive_manager.library import version_transfer
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from game_archive_manager.library.logical_game_merge_preview import preview_logical_game_merge
from test_logical_game_merge_preview import case
from test_version_transfer import _all_data


@pytest.fixture
def overlapping(case):
    path, lib, source, survivor, moving, preferred = case
    retained = lib.add_version(survivor, "Wii", "Special Edition")
    return path, lib, source, survivor, moving, preferred, retained


def review(case, **kwargs):
    path, _, source, survivor, moving, preferred, retained = case
    return duplicate.preview_duplicate_merge(path, source, survivor, **{
        "preferred_version_id": preferred, "retained_choices": (("wii", retained),), **kwargs})


def execute(case, plan=None, **flags):
    return duplicate.execute_duplicate_merge(case[0], case[0].parent / "backups",
        plan if plan is not None else review(case),
        **{"confirmed": True, "development_mode": True, **flags})


def codes(plan):
    return {b.code for b in plan.blockers}


@pytest.mark.parametrize("keep_source", [False, True])
def test_explicit_consolidation_preserves_retained_attachments(overlapping, keep_source):
    path, lib, source, survivor, moving, preferred, retained = overlapping
    keep, retire = (moving, retained) if keep_source else (retained, moving)
    PhysicalCollection(path).initialize()
    PhysicalCollection(path).set_copies(keep, "Owner", 2)
    DigitalArchive(path).initialize()
    DigitalArchive(path).mark_imported_verified(keep)
    other = lib.create_game("Independent Quest", "DS")
    before = _all_data(path)
    raw = path.read_bytes()
    plan = review(overlapping, preferred_version_id=keep, retained_choices=(("wii", keep),))
    assert plan.eligible_for_further_review, plan.as_text()
    assert plan == review(overlapping, preferred_version_id=keep, retained_choices=(("wii", keep),))
    assert plan.retired_version_ids == (retire,)
    assert "matching explicit edition labels" in plan.as_text()
    assert "do not prove equivalence" in plan.as_text()
    assert "No files inspected" in plan.as_text()
    assert path.read_bytes() == raw
    ordinary = preview_logical_game_merge(path, source, survivor, preferred_version_id=keep)
    assert not ordinary.eligible_for_further_review
    result = execute(overlapping, plan)
    assert result.retired_game_id == source and result.survivor_game_id == survivor
    assert result.retired_version_ids == (retire,)
    assert result.preferred_version_id == keep
    assert _all_data(Path(result.backup_path)) == before
    after = _all_data(path)
    for name in before[1]:
        if name not in {"games", "game_versions"}:
            assert after[1][name] == before[1][name]
    assert {r[0] for r in after[1]["games"]} == {survivor, other}
    assert {r[0] for r in after[1]["game_versions"]} == {r[0] for r in before[1]["game_versions"]} - {retire}
    for row in after[1]["game_versions"]:
        if row[1] != other:
            assert row[1] == survivor
            assert row[4] == int(row[0] == keep)
    audit = next(r for r in after[1]["gam_editor_audit"] if r[0] == result.audit_id)
    assert audit[1] == "merge_duplicate_versions"
    assert json.loads(audit[2]) == [source, survivor]
    old, new = json.loads(audit[3]), json.loads(audit[4])
    assert old["retired_version_ids"] == new["retired_version_ids"] == [retire]
    assert old["retained_choices"] == [["wii", keep]]
    assert old["pre_merge_state_token"] == plan.merge.state_token
    assert old["backup_filename"] == Path(result.backup_path).name
    assert retire in {r[0] for r in old["game_versions"]}
    assert retire not in {r[0] for r in new["game_versions"]}


@pytest.mark.parametrize("edition", ["Deluxe Edition", "", "Collector's Edition"])
def test_distinct_or_missing_edition_is_not_equivalent(overlapping, edition):
    path, _, _, _, _, _, retained = overlapping
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE game_versions SET edition=? WHERE id=?", (edition, retained))
    raw = path.read_bytes()
    plan = review(overlapping)
    assert "edition_conflict" in codes(plan)
    assert not plan.retired_version_ids
    with pytest.raises(ValueError, match="unresolved blockers"):
        execute(overlapping, plan)
    assert path.read_bytes() == raw


def test_unspecified_edition_labels_require_explicit_identity_choice(overlapping):
    path, _, _, _, moving, _, retained = overlapping
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE game_versions SET edition='' WHERE id IN (?,?)", (moving, retained))
    plan = review(overlapping, retained_choices=())
    assert "choice_required" in codes(plan)
    assert plan.groups[0].classification == "all edition labels unspecified"
    assert review(overlapping).eligible_for_further_review


@pytest.mark.parametrize("choices,code", [
    ((), "choice_required"),
    ((("wii", "unknown"),), "choice_required"),
    ((("xbox", "unknown"),), "unknown_choice"),
])
def test_missing_or_wrong_choices_block(overlapping, choices, code):
    assert code in codes(review(overlapping, retained_choices=choices))


@pytest.mark.parametrize("choices", [(("Wii", "x"),), (("wii", "x"), ("wii", "y")), {"wii": "x"}, (("wii",),)])
def test_malformed_choices_rejected(overlapping, choices):
    with pytest.raises(ValueError):
        review(overlapping, retained_choices=choices)


def test_preferred_version_must_survive(overlapping):
    assert "retired_preference" in codes(review(overlapping, preferred_version_id=overlapping[4]))


@pytest.mark.parametrize("module", ["physical", "digital"])
def test_retiring_version_attachments_block(overlapping, module):
    path, _, _, _, moving, _, _ = overlapping
    if module == "physical":
        PhysicalCollection(path).initialize()
        PhysicalCollection(path).set_copies(moving, "Owner", 1)
    else:
        DigitalArchive(path).initialize()
        DigitalArchive(path).mark_imported_verified(moving)
    before = path.read_bytes()
    plan = review(overlapping)
    assert "retiring_version_history" in codes(plan)
    assert not plan.eligible_for_further_review
    assert path.read_bytes() == before


def test_original_identity_policy_is_not_bypassed(overlapping):
    path, lib, source, survivor, _, _, _ = overlapping
    lib.create_game("Sample Game", "GBA")
    editor = LibraryTitleEditor(path, path.parent / "prior", development_mode=True)
    editor.keep_separate(source, survivor, reason="Distinct games", confirmed=True)
    assert {"keep_separate", "audit_history", "competing_title"} <= codes(review(overlapping))


def test_within_game_conflict_requires_separate_policy(overlapping):
    overlapping[1].add_version(overlapping[2], "Wii", "Special Edition")
    assert "within_game_conflict" in codes(review(overlapping))


def test_multiple_console_groups_require_every_choice(overlapping):
    path, lib, source, survivor, moving, preferred, retained = overlapping
    second = lib.add_version(source, "PS3")
    assert "choice_required" in codes(review(overlapping))
    choices = (("wii", retained), ("ps3", preferred))
    plan = review(overlapping, retained_choices=choices)
    assert plan.eligible_for_further_review, plan.as_text()
    assert set(plan.retired_version_ids) == {moving, second}
    result = execute(overlapping, plan)
    assert len(result.retained_version_ids) == 3


def test_no_overlap_uses_ordinary_merge(case):
    path, _, source, survivor, _, preferred = case
    plan = duplicate.preview_duplicate_merge(path, source, survivor, preferred_version_id=preferred)
    assert not plan.eligible_for_further_review
    assert "no_conflicts" in codes(plan)


@pytest.mark.parametrize("flags", [{"confirmed": False}, {"confirmed": 1},
                                  {"development_mode": False}, {"development_mode": 1}])
def test_explicit_confirmation(overlapping, flags):
    raw = overlapping[0].read_bytes()
    with pytest.raises(PermissionError):
        execute(overlapping, **flags)
    assert overlapping[0].read_bytes() == raw


def test_stale_or_forged_review(overlapping):
    path, lib, _, _, _, _, _ = overlapping
    plan = review(overlapping)
    raw = path.read_bytes()
    with pytest.raises(ValueError, match="changed since"):
        execute(overlapping, replace(plan, retired_version_ids=()))
    assert path.read_bytes() == raw
    lib.create_game("Unrelated Game", "GBA")
    with pytest.raises(ValueError, match="changed since"):
        execute(overlapping, plan)
    assert not (path.parent / "backups").exists()


def test_backup_failure_and_rollback(overlapping, monkeypatch):
    path = overlapping[0]
    before = _all_data(path)
    plan = review(overlapping)
    with monkeypatch.context() as m:
        m.setattr(version_transfer, "_state_token", lambda db: "bad")
        with pytest.raises(RuntimeError, match="backup does not match"):
            execute(overlapping, plan)
    assert _all_data(path) == before
    def fail(db, audit):
        assert db.execute("SELECT id FROM games WHERE id=?", (overlapping[2],)).fetchone() is None
        raise RuntimeError("injected duplicate audit failure")
    monkeypatch.setattr(duplicate, "_record_audit", fail)
    with pytest.raises(RuntimeError, match="injected duplicate audit failure"):
        execute(overlapping, plan)
    assert _all_data(path) == before
    backups = list((path.parent / "backups").iterdir())
    assert len(backups) == 1 and _all_data(backups[0]) == before


def test_unreviewed_mutation_rolls_back(overlapping, monkeypatch):
    path, lib, *_ = overlapping
    other = lib.create_game("Other Quest", "GBA")
    before = _all_data(path)
    original = duplicate._record_audit
    def mutate(db, audit):
        original(db, audit)
        db.execute("UPDATE games SET title='Unexpected' WHERE id=?", (other,))
    monkeypatch.setattr(duplicate, "_record_audit", mutate)
    with pytest.raises(RuntimeError, match="outside the reviewed operation"):
        execute(overlapping)
    assert _all_data(path) == before
