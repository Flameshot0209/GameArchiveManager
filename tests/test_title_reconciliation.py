"""Scope-preserving, read-only bridge tests using synthetic evidence/libraries."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace
import sqlite3

import pytest

from game_archive_manager.library.title_reconciliation import (
    evidence_signature, scan_reconciliation, scan_library_titles,
)


def game(gid, title, *platforms):
    return {"id": gid, "title": title, "versions": [
        {"id": f"{gid}-{i}", "platform": platform, "edition": ""}
        for i, platform in enumerate(platforms)]}


def alias_pairs(report):
    return {item.game_ids for item in report.recommendations if item.kind == "alias_conflict"}


def deferred(item, *, reason="Revisit after checking artwork"):
    return SimpleNamespace(game_ids=item.game_ids, kind=item.kind,
                           evidence_signature=item.evidence_signature,
                           reason=reason, created_at="2026-10-29T12:00:00Z", decision_id="decision-1")


def test_console_scoped_alias_does_not_become_global():
    snapshot = [game("a", "Unrelated Adventure", "DS", "Wii"), game("b", "Alternate Name", "Wii")]
    report = scan_reconciliation(snapshot, scoped_aliases={"a": [("Alternate Name", "DS")]})
    assert not alias_pairs(report)
    assert report.complete


def test_console_scoped_alias_finds_actual_console_owner():
    snapshot = [game("a", "Unrelated Adventure", "DS", "Wii"), game("b", "Alternate Name", "DS")]
    report = scan_reconciliation(snapshot, scoped_aliases={"a": [("Alternate Name", "DS")]})
    assert alias_pairs(report) == {("a", "b")}
    item = next(item for item in report.recommendations if item.kind == "alias_conflict")
    assert item.requires_confirmation
    assert item.recommendation.actions == ("keep_separate", "review_later")
    assert {v.version_id for g in item.games for v in g.versions} == {"a-0", "a-1", "b-0"}


def test_scoped_aliases_on_different_consoles_do_not_conflict():
    snapshot = [game("a", "Unrelated Adventure", "DS"), game("b", "Different Quest", "Wii")]
    aliases = {"a": [("Shared Source Name", "DS")], "b": [("Shared Source Name", "Wii")]}
    assert not alias_pairs(scan_reconciliation(snapshot, scoped_aliases=aliases))


def test_same_console_alias_owners_stay_ambiguous():
    snapshot = [game("a", "Unrelated Adventure", "DS"), game("b", "Different Quest", "DS")]
    aliases = {"a": [("Shared Source Name", "DS")], "b": [("Shared Source Name", "DS")]}
    report = scan_reconciliation(snapshot, scoped_aliases=aliases)
    assert alias_pairs(report) == {("a", "b")}
    assert not any("same_game_add_version" in i.recommendation.actions for i in report.recommendations)


def test_global_alias_overlapping_scoped_claim_is_reviewed():
    snapshot = [game("a", "Unrelated Adventure", "DS"), game("b", "Different Quest", "Wii")]
    aliases = {"a": [("Shared Source Name", "DS")], "b": [("Shared Source Name", "")]}
    assert alias_pairs(scan_reconciliation(snapshot, scoped_aliases=aliases)) == {("a", "b")}


def test_scoped_alias_uses_only_its_trusted_console_qualifier():
    snapshot = [game("a", "Unrelated Adventure", "DS", "Wii"), game("b", "Shared Source Name", "DS")]
    aliases = {"a": [("Shared Source Name (Wii version)", "DS")]}
    assert not alias_pairs(scan_reconciliation(snapshot, scoped_aliases=aliases))
    aliases = {"a": [("Shared Source Name (DS version)", "DS")]}
    assert alias_pairs(scan_reconciliation(snapshot, scoped_aliases=aliases)) == {("a", "b")}


def test_stored_canonical_qualifier_carries_across_actual_console_versions():
    snapshot = [game("a", "Unrelated Adventure", "PS3"), game("b", "Source Name (PS2 version)", "PS2", "PS3")]
    aliases = {"a": [("Source Name", "PS3")]}
    assert alias_pairs(scan_reconciliation(snapshot, scoped_aliases=aliases)) == {("a", "b")}


def test_keep_separate_pair_suppresses_only_confirmed_pair():
    snapshot = [game("a", "Example Adventure", "DS"), game("b", "Example Adventure", "Wii"),
                game("c", "Example Adventure", "PS3")]
    report = scan_reconciliation(snapshot, confirmed_separate=[("b", "a")])
    pairs = {item.game_ids for item in report.recommendations}
    assert ("a", "b") not in pairs
    assert ("a", "c") in pairs and ("b", "c") in pairs


def test_keep_separate_suppresses_scoped_alias_conflict():
    snapshot = [game("a", "Unrelated Adventure", "DS"), game("b", "Alternate Name", "DS")]
    report = scan_reconciliation(snapshot, scoped_aliases={"a": [("Alternate Name", "DS")]},
                                 confirmed_separate=[("b", "a")])
    assert not report.recommendations


def test_pair_separation_does_not_suppress_single_game_cosmetic_suggestion():
    snapshot = [game("a", "Example Adventure (DS version)", "DS"), game("b", "Example Adventure", "Wii")]
    report = scan_reconciliation(snapshot, confirmed_separate=[("b", "a")])
    assert any(item.game_ids == ("a",) and item.kind == "console_qualifier" for item in report.recommendations)


def test_review_later_remains_visible_with_reason_and_evidence():
    snapshot = [game("a", "Example Adventure", "DS"), game("b", "Example Adventure", "Wii")]
    first = scan_reconciliation(snapshot)
    saved = deferred(first.recommendations[0])
    restarted = scan_reconciliation(snapshot, deferred=[saved])
    assert restarted.recommendations == ()
    assert len(restarted.deferred) == 1
    assert restarted.deferred[0].deferred_reason == saved.reason
    assert restarted.deferred[0].deferred_at == saved.created_at
    assert restarted.saved_deferred[0].evidence_signature == saved.evidence_signature
    assert restarted.obsolete_deferred == ()


@pytest.mark.parametrize("change", ["title", "version_id", "platform", "edition", "alias"])
def test_changed_relevant_evidence_resurfaces_deferred_suggestion(change):
    snapshot = [game("a", "Example Adventure", "DS"), game("b", "Example Adventure", "Wii")]
    first = scan_reconciliation(snapshot)
    saved = deferred(first.recommendations[0])
    updated = deepcopy(snapshot)
    aliases = None
    if change == "title":
        updated[0]["title"] = "Example Adventures"
    elif change == "alias":
        aliases = {"a": [("Another Accepted Name", "DS")]}
    else:
        updated[0]["versions"][0][{"version_id": "id", "platform": "platform", "edition": "edition"}[change]] = {
            "version_id": "replacement-version", "platform": "PS3", "edition": "Remaster"}[change]
    report = scan_reconciliation(updated, scoped_aliases=aliases, deferred=[saved])
    assert report.recommendations
    assert report.deferred == ()
    assert len(report.obsolete_deferred) == 1


def test_disappeared_suggestion_keeps_saved_defer_history():
    snapshot = [game("a", "Example Adventure", "DS"), game("b", "Example Adventure", "Wii")]
    saved = deferred(scan_reconciliation(snapshot).recommendations[0])
    snapshot[1]["title"] = "Completely Distinct Puzzle"
    report = scan_reconciliation(snapshot, deferred=[saved])
    assert report.recommendations == ()
    assert report.deferred == ()
    assert report.obsolete_deferred == report.saved_deferred


def test_signature_ignores_input_order_and_irrelevant_owner_or_archive_fields():
    snapshot = [game("a", "Example Adventure", "DS", "Wii"), game("b", "Example Adventure", "PS3")]
    aliases = {"a": [("Another Name", "DS"), ("Other Name", "Wii")]}
    expected = scan_reconciliation(snapshot, scoped_aliases=aliases).recommendations[0].evidence_signature
    changed = deepcopy(snapshot[::-1])
    for g in changed:
        g["physical_owners"] = [{"owner": "Another owner", "quantity": 9}]
        g["versions"].reverse()
        for version in g["versions"]:
            version.update(file_path="never-read.bin", sha256="untrusted", verified=True)
    actual = scan_reconciliation(changed, scoped_aliases={"a": aliases["a"][::-1]})
    assert actual.recommendations[0].evidence_signature == expected


def test_adapter_copies_evidence_and_never_mutates_inputs():
    snapshot = [game("a", "Example Adventure", "DS"), game("b", "Example Adventure", "Wii")]
    original = deepcopy(snapshot)
    report = scan_reconciliation(snapshot)
    assert snapshot == original
    snapshot[0]["title"] = "Changed outside"
    assert report.recommendations[0].games[0].title == "Example Adventure"
    with pytest.raises(FrozenInstanceError):
        report.recommendations[0].evidence_signature = "changed"


def test_scoped_candidate_limit_reports_incomplete_instead_of_clean():
    snapshot = [game("a", "Different Original", "DS"), game("b", "Shared Name", "DS"),
                game("c", "Shared Name", "DS")]
    report = scan_reconciliation(snapshot, scoped_aliases={"a": [("Shared Name", "DS")]}, max_candidates=1)
    assert not report.complete
    assert set(report.incomplete_game_ids) == {"a", "b", "c"}


def test_shared_comparison_budget_marks_unprocessed_scoped_candidates():
    snapshot = [game("a", "Different Original", "DS"), game("b", "Shared Name", "DS")]
    report = scan_reconciliation(snapshot, scoped_aliases={"a": [("Shared Name", "DS")]}, max_comparisons=1)
    assert not report.complete
    assert set(report.incomplete_game_ids) == {"a", "b"}
    assert report.compared_pairs <= 1


@pytest.mark.parametrize("aliases", [
    {"missing": [("Alias", "DS")]}, {"a": ["global string would lose scope"]},
    {"a": [("Alias",)]}, {"a": [("", "DS")]}, {"a": [("Alias", None)]},
])
def test_invalid_or_unscoped_alias_input_fails_before_results(aliases):
    with pytest.raises((TypeError, ValueError)):
        scan_reconciliation([game("a", "A title", "DS")], scoped_aliases=aliases)


@pytest.mark.parametrize("pairs", [[("a", "a")], [("a", "missing")], [("a",)], ["ab"]])
def test_invalid_separate_context_is_rejected(pairs):
    with pytest.raises((TypeError, ValueError)):
        scan_reconciliation([game("a", "A title", "DS")], confirmed_separate=pairs)


def test_invalid_deferred_context_is_rejected():
    bad = SimpleNamespace(game_ids=("missing",), kind="title_format", evidence_signature="abc",
                          reason="later", created_at="today")
    with pytest.raises(ValueError, match="invalid game IDs"):
        scan_reconciliation([game("a", "A title", "DS")], deferred=[bad])


def test_empty_library_is_a_complete_read_only_result():
    report = scan_reconciliation([])
    assert report.complete and report.game_count == 0
    assert report.recommendations == report.deferred == ()


def test_library_scan_never_creates_missing_database(tmp_path):
    missing = tmp_path / "missing.sqlite3"
    with pytest.raises(FileNotFoundError):
        scan_library_titles(missing)
    assert not missing.exists()


def initialized_library(tmp_path):
    from game_archive_manager.library.database import LibraryDatabase
    from game_archive_manager.library.digital import DigitalArchive
    from game_archive_manager.library.physical import PhysicalCollection
    path = tmp_path / "library.sqlite3"
    core = LibraryDatabase(path)
    core.initialize()
    DigitalArchive(path).initialize()
    PhysicalCollection(path).initialize()
    a = core.create_game("Example Adventure", "DS")
    b = core.create_game("Example Adventure", "Wii")
    return path, a, b


def test_library_scan_is_byte_read_only_and_does_not_initialize_extension(tmp_path):
    path, a, b = initialized_library(tmp_path)
    before = path.read_bytes()
    directory_before = set(tmp_path.iterdir())
    report = scan_library_titles(path)
    assert {i.game_ids for i in report.recommendations} == {tuple(sorted((a, b)))}
    assert path.read_bytes() == before
    assert set(tmp_path.iterdir()) == directory_before
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'gam_editor_%'").fetchall() == []


def test_persisted_defer_survives_service_restart_and_changed_evidence_resurfaces(tmp_path):
    from game_archive_manager.library.editor_rename import LibraryTitleEditor
    path, a, b = initialized_library(tmp_path)
    service = LibraryTitleEditor(path, tmp_path / "backups", development_mode=True)
    item = scan_library_titles(path).recommendations[0]
    preview = service.preview_review_later(item.game_ids, item.kind, item.evidence_signature,
                                         reason="Check boxed edition")
    service.review_later(item.game_ids, item.kind, item.evidence_signature, reason="Check boxed edition",
                         confirmed=True, expected_state=preview.state_token)
    after = scan_library_titles(path)
    assert not after.recommendations
    assert len(after.deferred) == 1
    assert after.deferred[0].deferred_reason == "Check boxed edition"
    assert len(after.saved_deferred) == 1
    reopened = LibraryTitleEditor(path, tmp_path / "backups", development_mode=True)
    renamed = reopened.preview_rename(a, "Example Adventures", remember_old_title=False)
    reopened.rename_game(a, "Example Adventures", remember_old_title=False, confirmed=True,
                         expected_state=renamed.state_token)
    changed = scan_library_titles(path)
    assert changed.recommendations
    assert not changed.deferred
    assert changed.obsolete_deferred


def test_persisted_separate_pair_survives_restart(tmp_path):
    from game_archive_manager.library.editor_rename import LibraryTitleEditor
    path, a, b = initialized_library(tmp_path)
    service = LibraryTitleEditor(path, tmp_path / "backups", development_mode=True)
    preview = service.preview_keep_separate(a, b, reason="Different console adaptations")
    service.keep_separate(a, b, reason="Different console adaptations", confirmed=True,
                          expected_state=preview.state_token)
    restarted = scan_library_titles(path)
    assert not restarted.recommendations
    assert restarted.complete
