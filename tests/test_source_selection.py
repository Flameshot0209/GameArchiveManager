"""Generated source metadata only; no network, archive access or library writes."""
from dataclasses import replace

import pytest

from game_archive_manager.library.archive_matching import (
    MatchCatalog, VersionName, ScopedAlias, PackageName,
)
from game_archive_manager.library.source_selection import (
    SourcePolicy, SourceRequest, SourceCandidate, review_source_candidates,
)
from game_archive_manager.library import source_selection as module


CATALOG = MatchCatalog((
    VersionName("g", "v", "Generated Adventure", "PS2"),
    VersionName("g", "special", "Generated Adventure", "PS2", "Special"),
    VersionName("g", "other-platform", "Generated Adventure", "PS3"),
    VersionName("sequel", "v2", "Generated Adventure II", "PS2"),
    VersionName("other", "v3", "Another Adventure", "PS2"),
), (ScopedAlias("g", "Fixture Adventure", "PS2"),
    ScopedAlias("other", "Shared Alias", "PS2"),
    ScopedAlias("g", "Shared Alias", "PS2"),
    ScopedAlias("g", "Wrong Console Alias", "PS3")))
POLICY = SourcePolicy("fixture-source", "PS2", ("English", "Japanese"),
                      ("USA", "Europe", "Japan"), (".zip",), ((".iso",), (".bin", ".cue")))
REQUEST = SourceRequest("v")
PENDING = ("v", "v2")


def candidate(cid="one", **kwargs):
    return replace(SourceCandidate(cid, "fixture-source", "PS2",
        "Generated Adventure", "", "", "", ("English",), "USA", ".zip", (".iso",)), **kwargs)


def review(*candidates, catalog=CATALOG, policy=POLICY, request=REQUEST, pending=PENDING):
    return review_source_candidates(catalog, pending, request, policy, candidates,
                                    development_mode=True)


@pytest.mark.parametrize("changes,status", [
    ({"source_id": "foreign"}, "wrong_source"),
    ({"platform": "PS3"}, "wrong_console"),
    ({"title": "Generated Adventure II"}, "different_identity"),
    ({"title": "Generated Adventure III"}, "different_identity"),
    ({"title": "Generated Adventure (Japan)"}, "different_identity"),
    ({"title": "Wrong Console Alias"}, "different_identity"),
    ({"edition": "Special"}, "different_identity"),
    ({"title": "Shared Alias"}, "ambiguous_identity"),
    ({"edition": None}, "ambiguous_identity"),
    ({"revision": None}, "unknown_release"),
    ({"disc": None}, "unknown_release"),
    ({"revision": "2"}, "different_release"),
    ({"disc": "2"}, "different_release"),
    ({"languages": ()}, "unknown_language"),
    ({"languages": ("French",)}, "language_excluded"),
    ({"region": None}, "unknown_region"),
    ({"region": "World"}, "region_excluded"),
    ({"archive_format": None}, "unknown_format"),
    ({"output_formats": ()}, "unknown_format"),
    ({"archive_format": ".rar"}, "format_excluded"),
    ({"output_formats": (".exe",)}, "format_excluded"),
    ({"output_formats": (".bin",)}, "format_excluded"),
    ({"output_formats": (".iso", ".exe")}, "format_excluded"),
])
def test_rejects_incompatible_or_unproven_candidate(changes, status):
    result = review(candidate(**changes))
    assert result.status == "no_eligible_candidate" and result.recommended is None
    assert result.decisions[0].status == status and result.decisions[0].rank is None


def test_scoped_alias_console_qualifier_and_multifile_format():
    item = candidate(title="fixture adventure (PS2 version)", output_formats=(".cue", ".bin"))
    result = review(item)
    assert result.status == "unique_candidate" and result.recommended is item
    assert result.decisions[0].matched_version_ids == ("v",)


def test_language_priority_then_region_priority_not_input_order():
    items = (candidate("japan", languages=("Japanese",), region="USA"),
             candidate("europe", languages=("English",), region="Europe"),
             candidate("usa", languages=("Japanese", "English"), region="USA"))
    for order in (items, tuple(reversed(items))):
        result = review(*order)
        assert result.recommended.candidate_id == "usa"
        assert {d.candidate.candidate_id: d.rank for d in result.decisions} == {
            "japan": (1, 0), "europe": (0, 1), "usa": (0, 0)}


def test_priority_is_explicit_and_no_silent_language_fallback():
    japanese = replace(POLICY, language_priority=("Japanese",), region_priority=("Japan",))
    result = review(candidate("en"), candidate("ja", languages=("Japanese",), region="Japan"),
                    policy=japanese)
    assert result.recommended.candidate_id == "ja"
    assert result.decisions[0].status == "language_excluded"


def test_equal_best_rank_never_uses_candidate_id_or_alias_as_tiebreaker():
    first = candidate("z")
    second = candidate("a", title="Fixture Adventure")
    result = review(first, second, candidate("lower", region="Japan"))
    assert result.status == "ambiguous_best_rank" and result.recommended is None
    assert all(d.status == "eligible" for d in result.decisions)


def test_package_name_collision_keeps_both_ids_and_refuses_single_version():
    catalog = replace(CATALOG, packages=(PackageName("bundle", "Generated Adventure", "PS2", ("v", "v2")),))
    decision, = review(candidate(), catalog=catalog).decisions
    assert decision.status == "ambiguous_identity"
    assert decision.matched_version_ids == ("v",)
    assert decision.matched_package_ids == ("bundle",)


def test_exact_revision_and_disc_when_explicitly_requested():
    request = SourceRequest("v", revision="Rev 1", disc="Disc 2")
    result = review(candidate("wrong"), candidate("right", revision="Rev 1", disc="Disc 2"),
                    request=request)
    assert result.recommended.candidate_id == "right"
    assert result.decisions[0].status == "different_release"


def test_pending_snapshot_must_contain_exact_known_version():
    for pending in ((), ("v2",), ("v", "missing"), ("v", "v"), ["v"]):
        with pytest.raises(ValueError, match="pending"):
            review(candidate(), pending=pending)
    with pytest.raises(ValueError, match="console"):
        review(candidate(), policy=replace(POLICY, platform="PS3"))


def test_explicit_opt_in_unique_bounded_metadata(monkeypatch):
    with pytest.raises(PermissionError):
        review_source_candidates(CATALOG, PENDING, REQUEST, POLICY, (candidate(),),
                                 development_mode=1)
    with pytest.raises(ValueError, match="candidate"):
        review(candidate(), candidate())
    monkeypatch.setattr(module, "MAX_CANDIDATES", 1)
    with pytest.raises(ValueError, match="bounded"):
        review(candidate(), candidate("two"))
    assert review().status == "no_eligible_candidate"


@pytest.mark.parametrize("changes", [
    {"language_priority": ()}, {"language_priority": ("English", "english")},
    {"region_priority": []}, {"archive_formats": ("ZIP",)},
    {"output_combinations": ((".iso",), (".iso",))},
])
def test_invalid_policy(changes):
    with pytest.raises(ValueError):
        replace(POLICY, **changes)


@pytest.mark.parametrize("changes", [
    {"languages": ["English"]}, {"languages": ("English", "ENGLISH")},
    {"archive_format": "zip"}, {"output_formats": (".ISO",)},
    {"edition": " "}, {"title": "bad\nname"},
])
def test_invalid_candidate_metadata(changes):
    with pytest.raises(ValueError):
        candidate(**changes)
