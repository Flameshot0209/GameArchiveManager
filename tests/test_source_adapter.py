"""Console-first complete search against generated metadata and fixture libraries."""
from dataclasses import replace

import pytest

from game_archive_manager.library import source_adapter as module
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.pending_download_review import read_pending_snapshot
from game_archive_manager.library.source_adapter import (
    FixtureSourceCatalog, build_source_query, search_fixture_catalog,
    review_fixture_source, revalidate_fixture_source,
)
from game_archive_manager.library.source_selection import SourceRequest
from test_archive_match_catalog import library, aliases, execute, package
from test_source_selection import candidate, POLICY


@pytest.fixture
def setup(library):
    path, gid, vid, special, portable, second, second_vid = library
    DigitalArchive(path).initialize()
    aliases(path)
    execute(path, "INSERT INTO game_title_aliases VALUES ('a',?,'Old Game','PS2','date')", (gid,))
    execute(path, "INSERT INTO game_title_aliases VALUES ('b',?,'Portable Alias','PSP','date')", (gid,))
    return path, gid, vid, special, portable, second_vid


def capture(path, platform="PS2"):
    return read_pending_snapshot(path, platform=platform, development_mode=True)


def catalog(*rows, revision=1):
    return FixtureSourceCatalog(POLICY.source_id, revision, rows)


def review(snap, vid, source, policy=POLICY, **kwargs):
    return review_fixture_source(snap, SourceRequest(vid, **kwargs), policy, source,
                                 development_mode=True)


def test_console_first_then_title_then_rank_preserves_release_variants(setup):
    path, gid, vid, special, portable, second_vid = setup
    before = path.read_bytes()
    source = catalog(
        candidate("z", title="Game One", region="Europe"),
        candidate("a", title="Old Game (PS2 version)", region="USA"),
        candidate("other-console", title="Game One", platform="PSP"),
        candidate("other-game", title="Game Two"),
        candidate("other-edition", title="Game One", edition="Special Edition"),
        candidate("other-language", title="Game One", languages=("French",)),
        candidate("other-revision", title="Game One", revision="Rev 2"),
        candidate("wrong-format", title="Game One", output_formats=(".exe",)),
        candidate("wrong-alias", title="Portable Alias"),
    )
    result = review(capture(path), vid, source)
    assert result.result.query.title_keys == ("game one", "old game")
    assert result.result.query.platform == "ps2"
    assert result.result.console_rows_examined == 8
    assert result.result.source_revision == 1
    assert result.selection.recommended.candidate_id == "a"
    assert {d.candidate.candidate_id: d.status for d in result.selection.decisions} == {
        "a": "eligible", "z": "eligible", "other-edition": "different_identity",
        "other-language": "language_excluded", "other-revision": "different_release",
        "wrong-format": "format_excluded",
    }
    assert path.read_bytes() == before


def test_equal_rank_and_empty_search_are_distinct(setup):
    path, _, vid, *_ = setup
    snap = capture(path)
    source = catalog(candidate("a", title="Game One"), candidate("b", title="Old Game"))
    result = review(snap, vid, source)
    assert result.selection.status == "ambiguous_best_rank"
    assert result.selection.recommended is None
    empty = review(snap, vid, catalog(candidate(title="Game Two")))
    assert empty.result.console_rows_examined == 1
    assert not empty.result.candidates
    assert empty.selection.status == "no_eligible_candidate"


def test_source_catalog_order_is_not_a_tiebreaker(setup):
    path, _, vid, *_ = setup
    snap = capture(path)
    first = catalog(candidate("a", title="Game One"), candidate("b", title="Old Game", region="Europe"))
    second = replace(first, candidates=tuple(reversed(first.candidates)))
    assert review(snap, vid, first) == review(snap, vid, second)


def test_revalidate_unchanged_and_refuse_changed_search_evidence(setup):
    path, _, vid, *_ = setup
    snap = capture(path)
    source = catalog(candidate(title="Game One"))
    reviewed = review(snap, vid, source)
    assert revalidate_fixture_source(reviewed, capture(path), source, development_mode=True) == reviewed
    for altered in (replace(source, revision=2),
                    catalog(candidate(title="Game One", region="Europe")),
                    catalog(candidate(title="Game One"), candidate("new", title="Old Game"))):
        with pytest.raises(ValueError, match="changed"):
            revalidate_fixture_source(reviewed, capture(path), altered, development_mode=True)


def test_revalidate_refuses_preferred_or_verified_change(setup):
    path, gid, vid, special, *_ = setup
    source = catalog(candidate(title="Game One"))
    reviewed = review(capture(path), vid, source)
    LibraryDatabase(path).set_preferred_version(gid, special)
    with pytest.raises(ValueError, match="pending"):
        revalidate_fixture_source(reviewed, capture(path), source, development_mode=True)
    LibraryDatabase(path).set_preferred_version(gid, vid)
    DigitalArchive(path).mark_imported_verified(vid)
    with pytest.raises(ValueError, match="pending"):
        revalidate_fixture_source(reviewed, capture(path), source, development_mode=True)


def test_package_deferred_before_search(setup):
    path, _, vid, _, _, second_vid = setup
    package(path, (vid, second_vid))
    with pytest.raises(ValueError, match="pending"):
        build_source_query(capture(path), SourceRequest(vid), POLICY, development_mode=True)


def test_foreign_source_and_console_policy_refused(setup):
    path, _, vid, *_ = setup
    snap = capture(path)
    query = build_source_query(snap, SourceRequest(vid), POLICY, development_mode=True)
    with pytest.raises(ValueError, match="source|Source"):
        search_fixture_catalog(FixtureSourceCatalog("foreign", 1, ()), query, development_mode=True)
    with pytest.raises(ValueError, match="console"):
        build_source_query(snap, SourceRequest(vid), replace(POLICY, platform="PSP"),
                           development_mode=True)


def test_over_limit_search_refuses_partial_recommendation(setup, monkeypatch):
    path, _, vid, *_ = setup
    snap = capture(path)
    monkeypatch.setattr(module, "MAX_CANDIDATES", 1)
    source = catalog(candidate("a", title="Game One"), candidate("b", title="Old Game", region="Europe"))
    with pytest.raises(ValueError, match="no partial selection"):
        review(snap, vid, source)


def test_over_limit_alias_keys_refuses_query(setup, monkeypatch):
    path, _, vid, *_ = setup
    monkeypatch.setattr(module, "MAX_QUERY_TITLES", 1)
    with pytest.raises(ValueError, match="title count"):
        build_source_query(capture(path), SourceRequest(vid), POLICY, development_mode=True)


@pytest.mark.parametrize("changes", [
    {"revision": -1}, {"revision": True}, {"candidates": []},
    {"candidates": (candidate(), candidate())},
    {"candidates": (candidate(source_id="foreign"),)},
])
def test_invalid_fixture_catalog(changes):
    with pytest.raises(ValueError):
        replace(catalog(), **changes)


def test_catalog_size_bound(monkeypatch):
    monkeypatch.setattr(module, "MAX_SOURCE_ROWS", 1)
    with pytest.raises(ValueError, match="Bounded"):
        catalog(candidate("a"), candidate("b"))


@pytest.mark.parametrize("changes", [
    {"platform": "PS2"}, {"title_keys": ()},
    {"title_keys": ("game one", "game one")},
    {"title_keys": ("Game One",)}, {"title_keys": ("old game", "game one")},
])
def test_invalid_query_refused(setup, changes):
    path, _, vid, *_ = setup
    query = build_source_query(capture(path), SourceRequest(vid), POLICY, development_mode=True)
    with pytest.raises(ValueError, match="query"):
        search_fixture_catalog(catalog(), replace(query, **changes), development_mode=True)


def test_all_entrypoints_require_explicit_opt_in():
    for action, args in (
        (build_source_query, (None, None, None)),
        (search_fixture_catalog, (None, None)),
        (review_fixture_source, (None, None, None, None)),
        (revalidate_fixture_source, (None, None, None)),
    ):
        with pytest.raises(PermissionError):
            action(*args, development_mode=1)
