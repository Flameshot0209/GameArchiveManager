"""Pure recommendation contracts; no editor, database or archive writes."""

from copy import deepcopy
from dataclasses import FrozenInstanceError

import pytest

from game_archive_manager.library.title_recommendations import (
    KEEP_SEPARATE, RENAME_OR_ALIAS, REVIEW_LATER, SAME_GAME_ADD_VERSION,
    scan_titles,
)


def game(identifier, title, *platforms, edition=""):
    return {"id": identifier, "title": title, "versions": [
        {"id": f"{identifier}-{position}", "platform": platform, "edition": edition,
         "is_preferred": position == 0}
        for position, platform in enumerate(platforms)
    ]}


def pairs(report):
    return tuple(item for item in report.recommendations if len(item.games) == 2)


def test_whitespace_recommendation_preserves_original_and_requires_confirmation():
    report = scan_titles([game("g1", "  Steins;Gate   Elite  ", "PS4")])
    assert report.complete and report.game_count == 1 and report.compared_pairs == 0
    item, = report.recommendations
    assert item.kind == "title_format"
    assert item.games[0].title == "  Steins;Gate   Elite  "
    assert item.proposed_title == "Steins;Gate Elite"
    assert item.requires_confirmation is True
    assert item.actions == (RENAME_OR_ALIAS, REVIEW_LATER)


def test_actual_console_qualifier_can_be_proposed_without_losing_versions():
    report = scan_titles([game("g1", "  Sonic  Colors (DS version) ", "DS", "Wii")])
    item, = report.recommendations
    assert item.kind == "console_qualifier" and item.proposed_title == "Sonic Colors"
    assert item.games[0].title == "  Sonic  Colors (DS version) "
    assert [(v.version_id, v.platform, v.edition) for v in item.games[0].versions] == [
        ("g1-0", "DS", ""), ("g1-1", "Wii", "")]


@pytest.mark.parametrize("title,platforms", [
    ("Sonic Colors (Wii version)", ("PS2",)),
    ("Adventure (USA)", ("PS2",)),
    ("Adventure (EN, JP)", ("PS2",)),
    ("Persona 5 Royal", ("PS5",)),
    ("FINAL FANTASY VII", ("PS1",)),
    ("Adventure (PS2)", ()),
])
def test_significant_spelling_is_not_automatically_corrected(title, platforms):
    report = scan_titles([game("g1", title, *platforms)])
    assert report.complete and report.recommendations == ()


def test_same_console_equivalent_names_require_duplicate_review():
    report = scan_titles([
        game("g1", "Example Adventure (PS2)", "PS2"),
        game("g2", "Example Adventure (PS2 version)", "PS2"),
    ])
    item, = pairs(report)
    assert item.kind == "exact_title_review"
    assert item.game_ids == ("g1", "g2") and item.proposed_title is None
    assert SAME_GAME_ADD_VERSION not in item.actions and KEEP_SEPARATE in item.actions


def test_disjoint_console_identity_is_only_an_explicit_association_option():
    report = scan_titles([
        game("g1", "Sonic Colors (DS version)", "DS"),
        game("g2", "Sonic Colors (Wii version)", "Wii"),
    ])
    item, = pairs(report)
    assert item.kind == "related_console_versions"
    assert item.actions == (SAME_GAME_ADD_VERSION, KEEP_SEPARATE, REVIEW_LATER)
    assert item.requires_confirmation and item.proposed_title is None
    assert [v.version_id for g in item.games for v in g.versions] == ["g1-0", "g2-0"]


def test_edition_evidence_prevents_a_same_game_association_option():
    report = scan_titles([
        game("g1", "Adventure", "PS3", edition="Original"),
        game("g2", "Adventure", "PS4", edition="Royal"),
    ])
    item, = pairs(report)
    assert item.kind == "exact_title_review"
    assert SAME_GAME_ADD_VERSION not in item.actions
    assert item.games[1].versions[0].edition == "Royal"


@pytest.mark.parametrize("left,right", [
    ("Final Fantasy VII", "Final Fantasy VIII"),
    ("Batman Arkham Asylum", "Batman Arkham City"),
    ("Unrelated Puzzle", "Space Racing"),
])
def test_distinct_sequels_subtitles_and_unrelated_games_are_not_duplicate_candidates(left, right):
    report = scan_titles([game("g1", left, "PS2"), game("g2", right, "PS2")])
    assert pairs(report) == ()


@pytest.mark.parametrize("left,right", [
    ("Persona 5", "Persona 5 Royal"),
    ("Resident Evil 4", "Resident Evil 4 Remake"),
    ("Final Fantasy II", "Final Fantasy 2"),
    ("Tetris", "Tetriss"),
])
def test_similarity_is_advisory_not_a_duplicate_or_same_game_assertion(left, right):
    report = scan_titles([game("g1", left, "PS3"), game("g2", right, "PS4")])
    item, = pairs(report)
    assert item.kind == "similar_title_review"
    assert SAME_GAME_ADD_VERSION not in item.actions
    assert item.proposed_title is None and item.requires_confirmation


def test_accepted_alias_conflict_exposes_both_ids_without_selecting_an_owner():
    report = scan_titles([
        game("g1", "Curated Adventure", "PS2"),
        game("g2", "Legacy Store Label", "PS3"),
    ], aliases={"g1": ["Legacy Store Label"]})
    item, = pairs(report)
    assert item.kind == "alias_conflict" and item.game_ids == ("g1", "g2")
    assert item.proposed_title is None
    assert item.actions == (KEEP_SEPARATE, REVIEW_LATER)


def test_shared_aliases_remain_ambiguous_instead_of_choosing_one_game():
    report = scan_titles([
        game("g1", "First Game", "PS2"), game("g2", "Second Game", "PS3"),
    ], aliases={"g1": ["Common Name"], "g2": ["Common Name"]})
    item, = pairs(report)
    assert item.kind == "alias_conflict" and SAME_GAME_ADD_VERSION not in item.actions


def test_confirmed_separate_ids_survive_title_changes_and_do_not_hide_cosmetic_suggestions():
    snapshot = [game("g1", "  Same  Game  ", "PS2"), game("g2", "Same Game", "PS3")]
    report = scan_titles(snapshot, confirmed_separate=[("g2", "g1")])
    assert pairs(report) == ()
    cosmetic, = report.recommendations
    assert cosmetic.game_ids == ("g1",) and cosmetic.proposed_title == "Same Game"
    snapshot[0]["title"] = "New Shared Name"
    snapshot[1]["title"] = "New Shared Name"
    assert scan_titles(snapshot, confirmed_separate=[("g1", "g2")]).recommendations == ()


def test_confirmed_separation_also_suppresses_conflicting_alias_pair():
    report = scan_titles([
        game("g1", "One", "PS2"), game("g2", "Two", "PS3"),
    ], aliases={"g1": ["Shared"], "g2": ["Shared"]}, confirmed_separate=[("g2", "g1")])
    assert report.complete and report.recommendations == ()


def test_unknown_version_evidence_cannot_offer_console_association():
    report = scan_titles([game("g1", "Same Game"), game("g2", "Same Game", "PS3")])
    item, = pairs(report)
    assert item.kind == "exact_title_review" and SAME_GAME_ADD_VERSION not in item.actions


def test_qualifier_only_names_do_not_match_on_an_empty_logical_identity():
    report = scan_titles([game("g1", "(PS2)", "PS2"), game("g2", "(PS3)", "PS3")])
    assert pairs(report) == ()
    assert all(SAME_GAME_ADD_VERSION not in item.actions for item in report.recommendations)


def test_snapshot_and_decision_inputs_are_unchanged_and_results_are_immutable():
    snapshot = [game("g2", "Same Game", "PS3"), game("g1", "Same Game (PS2)", "PS2")]
    snapshot[0]["versions"][0].update({"physical_owners": [{"owner": "Owner", "quantity": 2}],
                                    "sha256": "historical-evidence", "file_path": "DO_NOT_PROBE.iso"})
    aliases = {"g1": ["Old Store Name"]}
    separate = []
    before = deepcopy((snapshot, aliases, separate))
    report = scan_titles(snapshot, aliases=aliases, confirmed_separate=separate)
    assert (snapshot, aliases, separate) == before
    original = report.recommendations[0].games[0].title
    snapshot[0]["title"] = "Caller changed its copy"
    aliases["g1"].append("Another Alias")
    assert report.recommendations[0].games[0].title == original
    with pytest.raises(FrozenInstanceError):
        report.recommendations[0].proposed_title = "Modified"
    with pytest.raises(FrozenInstanceError):
        report.recommendations[0].games[0].title = "Modified"
    with pytest.raises(FrozenInstanceError):
        report.recommendations[0].games[0].versions[0].edition = "Modified"


def test_repeated_and_permuted_inputs_produce_the_same_report():
    snapshot = [game("g3", "Unrelated", "GBA"), game("g2", "Same Game", "PS4", "PS3"),
                game("g1", "Same Game (PS2)", "PS2")]
    first = scan_titles(snapshot, aliases={"g1": ["Alias B", "Alias A"]})
    changed_order = deepcopy(list(reversed(snapshot)))
    changed_order[1]["versions"].reverse()
    assert first == scan_titles(changed_order, aliases={"g1": ["Alias A", "Alias B"]})
    assert first == scan_titles(snapshot, aliases={"g1": ["Alias B", "Alias A"]})


def test_candidate_limit_reports_crowded_identity_as_incomplete():
    report = scan_titles([game(f"g{i}", "Same Game", "PS2") for i in range(3)], max_candidates=1)
    assert not report.complete and report.incomplete_game_ids == ("g0", "g1", "g2")
    assert report.compared_pairs == 0 and report.recommendations == ()


def test_comparison_budget_reports_unexamined_games_instead_of_claiming_a_clean_scan():
    report = scan_titles([game(f"g{i}", "Same Game", "PS2") for i in range(3)], max_comparisons=1)
    assert report.compared_pairs == 1
    assert not report.complete and report.incomplete_game_ids == ("g0", "g1", "g2")
    assert len(pairs(report)) == 1


def test_alias_comparisons_share_the_global_work_budget(monkeypatch):
    from game_archive_manager.library import title_recommendations as module
    original = module.title_relation
    calls = []
    def counted(left, right):
        calls.append((left, right))
        return original(left, right)
    monkeypatch.setattr(module, "title_relation", counted)
    report = scan_titles([
        game("g1", "Different First Story", "PS2"),
        game("g2", "Unrelated Second Record", "PS3"),
    ], aliases={
        "g1": ["Sharedword Orange Refrigerator", "Sharedword Zebra Watermelon"],
        "g2": ["Sharedword Bicycle Mountain", "Sharedword Jupiter Toolbox"],
    }, max_comparisons=1)
    assert len(calls) == 1 and report.compared_pairs == 1
    assert report.incomplete_game_ids == ("g1", "g2") and not report.complete
    assert report.recommendations == ()


@pytest.mark.parametrize("name", ["max_candidates", "max_comparisons"])
@pytest.mark.parametrize("value", [True, 0, -1, 1.5, "2", None])
def test_invalid_limits_fail_explicitly(name, value):
    with pytest.raises(ValueError, match="positive integer"):
        scan_titles([], **{name: value})


@pytest.mark.parametrize("snapshot", [
    [game("g1", "One"), game("g1", "Two")],
    [game("g1", "One", "PS2"), {"id": "g2", "title": "Two", "versions": [{"id": "g1-0", "platform": "PS3"}]}],
    [{"id": " g1 ", "title": "One"}],
    [{"id": "g1", "title": "  "}],
    [{"id": "g1", "title": "One", "versions": [{"id": "v1", "platform": ""}]}],
])
def test_malformed_or_duplicate_snapshot_identity_is_rejected(snapshot):
    with pytest.raises(ValueError):
        scan_titles(snapshot)


@pytest.mark.parametrize("kwargs", [
    {"aliases": {"missing": ["Alias"]}},
    {"aliases": {"g1": [""]}},
    {"confirmed_separate": [("g1", "missing") ]},
    {"confirmed_separate": [("g1", "g1")]},
    {"confirmed_separate": [("g1",)]},
])
def test_invalid_alias_and_separation_context_cannot_silently_change_identity(kwargs):
    with pytest.raises(ValueError):
        scan_titles([game("g1", "One"), game("g2", "Two")], **kwargs)


@pytest.mark.parametrize("snapshot,kwargs", [
    ("not-a-snapshot", {}),
    (["not-a-game"], {}),
    ([{"id": 3, "title": "One"}], {}),
    ([{"id": "g1", "title": "One", "versions": None}], {}),
    ([game("g1", "One")], {"aliases": {"g1": "not-a-name-list"}}),
    ([game("g1", "One")], {"confirmed_separate": ["g1"]}),
])
def test_invalid_record_shapes_fail_explicitly(snapshot, kwargs):
    with pytest.raises(TypeError):
        scan_titles(snapshot, **kwargs)


def test_empty_snapshot_is_a_complete_empty_read_only_result():
    report = scan_titles([])
    assert report.complete and report.game_count == 0
    assert report.recommendations == () and report.compared_pairs == 0


def test_scan_uses_no_file_database_or_archive_operations(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("A pure title scan must not perform file I/O")
    monkeypatch.setattr("builtins.open", forbidden)
    report = scan_titles([game("g1", "Tetris", "GB"), game("g2", "Tetriss", "GBA")])
    assert len(pairs(report)) == 1 and report.complete
