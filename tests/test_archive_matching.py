"""Matching tests use only immutable synthetic library and inventory evidence."""
from dataclasses import replace

import pytest

from game_archive_manager.library.archive_inventory import ArchiveInventory, InventoryScope
from game_archive_manager.library.archive_matching import (
    MatchCatalog, PackageName, ScopedAlias, VersionName, match_archive_inventory,
)
from game_archive_manager.library.archive_path_evidence import LocatedArchiveEvidence
from game_archive_manager.library.drive_identity import ArchiveLocation

VOLUME = "01234567-89ab-4cde-8012-3456789abcde"
DIRECTORY = "D:\\Archive"
SCOPE = InventoryScope(DIRECTORY, VOLUME, (".iso", ".zip", ".gba", ".cso"))


def evidence(filename, file_id="file"):
    path = DIRECTORY + "\\" + filename
    return LocatedArchiveEvidence(ArchiveLocation(VOLUME, path[3:]), path, file_id, 123, "stamp")


def inventory(*names):
    return ArchiveInventory(SCOPE, tuple(evidence(n, f"file-{i}") for i, n in enumerate(names)),
                            (), len(names), True)


def version(gid, vid, title, platform="PS2", edition=""):
    return VersionName(gid, vid, title, platform, edition)


def match(filename, *versions, platform="PS2", aliases=(), packages=()):
    return match_archive_inventory(inventory(filename), MatchCatalog(versions, aliases, packages),
                                   platform=platform).matches[0]


def ids(result):
    return {s.target.target_id for s in result.suggestions}


@pytest.mark.parametrize("filename,expected", [
    ("Kingdom Hearts.iso", "v1"),
    ("Kingdom Hearts II.iso", "v2"),
    ("Kingdom Hearts 2.iso", None),
    ("Kingdom Hearts II Final Mix.iso", "v3"),
    ("Kingdom Hearts III.iso", None),
])
def test_sequel_and_edition_text_preserved(filename, expected):
    result = match(filename, version("g1", "v1", "Kingdom Hearts"),
                   version("g2", "v2", "Kingdom Hearts II"),
                   version("g3", "v3", "Kingdom Hearts II Final Mix"))
    assert ids(result) == ({expected} if expected else set())
    assert result.status == ("exact" if expected else "unmatched")
    assert result.requires_review


@pytest.mark.parametrize("filename,title", [
    ("Pokemon Emerald.gba", "Pokémon Emerald"),
    ("God of War - Chains of Olympus.cso", "God of War: Chains of Olympus"),
    ("Game_Name.iso", "Game Name"),
    ("Example -- Game.iso", "Example Game"),
])
def test_formatting_equivalence_is_review_only(filename, title):
    result = match(filename, version("g", "v", title))
    assert result.status == "normalized" and ids(result) == {"v"}
    assert result.suggestions[0].evidence[0].comparison == "formatting"
    assert result.requires_review


def test_case_whitespace_and_trusted_console_qualifier():
    result = match("example game.iso", version("g", "v", "Example   Game (PS2 version)"))
    assert result.status == "exact" and ids(result) == {"v"}
    assert result.suggestions[0].evidence[0].source == "trusted console qualifier"


@pytest.mark.parametrize("tag", ["USA", "Japan", "Europe", "World"])
def test_recognized_region_preserved_as_weaker_evidence(tag):
    result = match(f"Game ({tag}).iso", version("g", "v", "Game"))
    assert result.status == "normalized" and ids(result) == {"v"}
    assert any(e.region_removed == tag for e in result.suggestions[0].evidence)


@pytest.mark.parametrize("suffix", ["(Rev 1)", "(Disc 2)", "(Final Mix)", "(PS3)", "(Demo)", "(Beta)"])
def test_unrecognized_qualifiers_are_not_stripped(suffix):
    assert match(f"Game {suffix}.iso", version("g", "v", "Game")).status == "unmatched"


def test_region_fallback_cannot_hide_exact_regional_record():
    result = match("Game (USA).iso", version("g1", "v1", "Game"),
                   version("g2", "v2", "Game (USA)"))
    assert result.status == "ambiguous" and ids(result) == {"v1", "v2"}


def test_formatting_collision_cannot_hide_exact_match():
    result = match("Game-Name.iso", version("g1", "v1", "Game-Name"),
                   version("g2", "v2", "Game Name"))
    assert result.status == "ambiguous" and ids(result) == {"v1", "v2"}


def test_platform_is_explicit_not_inferred_from_extension():
    versions = (version("g", "v1", "Game", "PS2"), version("g", "v2", "Game", "PSP"))
    assert ids(match("Game.cso", *versions, platform="PS2")) == {"v1"}
    assert ids(match("Game.cso", *versions, platform="PSP")) == {"v2"}
    assert match("Game.cso", *versions, platform="GBA").status == "unmatched"


def test_edition_unspecified_keeps_all_versions_visible():
    versions = (version("g", "standard", "Game"), version("g", "deluxe", "Game", edition="Deluxe"))
    result = match("Game.iso", *versions)
    assert result.status == "ambiguous" and ids(result) == {"standard", "deluxe"}
    assert any(e.edition_unspecified for s in result.suggestions if s.target.target_id == "deluxe" for e in s.evidence)
    assert match("Game (Deluxe).iso", *versions).status == "exact"
    assert ids(match("Game - Deluxe.iso", *versions)) == {"deluxe"}


def test_single_edition_without_qualifier_is_not_exact():
    result = match("Game.iso", version("g", "v", "Game", edition="Collector"))
    assert result.status == "normalized" and result.suggestions[0].target.edition == "Collector"
    assert result.suggestions[0].evidence[0].edition_unspecified


def test_alias_scope_is_preserved_and_conflicts_remain_ambiguous():
    versions = (version("g1", "v1", "New Name"), version("g2", "v2", "Old Name"),
                version("g1", "v3", "New Name", "PSP"))
    alias = ScopedAlias("g1", "Old Name", "PS2")
    result = match("Old Name.iso", *versions, aliases=(alias,))
    assert result.status == "ambiguous" and ids(result) == {"v1", "v2"}
    assert match("Old Name.iso", *versions, aliases=(alias,), platform="PSP").status == "unmatched"


def test_global_alias_still_requires_review():
    result = match("Old Name.iso", version("g", "v", "New Name"),
                   aliases=(ScopedAlias("g", "Old Name"),))
    assert result.status == "exact" and result.requires_review
    assert result.suggestions[0].evidence[0].source == "global alias"


def test_package_is_a_single_distinct_target_not_member_matches():
    versions = (version("g1", "v1", "Game One"), version("g2", "v2", "Game Two"))
    pkg = PackageName("p", "Collection", "PS2", ("v1", "v2"))
    result = match("Collection.iso", *versions, packages=(pkg,))
    assert result.status == "exact" and ids(result) == {"p"}
    target = result.suggestions[0].target
    assert target.kind == "package" and target.member_version_ids == ("v1", "v2")
    assert target.game_id is None
    assert ids(match("Game One.iso", *versions, packages=(pkg,))) == {"v1"}


def test_package_and_game_name_conflict_visible_even_if_ids_equal():
    result = match("Collection.iso", version("g", "same", "Collection"),
                   packages=(PackageName("same", "Collection", "PS2", ("same",)),))
    assert result.status == "ambiguous"
    assert {s.target.kind for s in result.suggestions} == {"package", "version"}


def test_invalid_catalog_relationships():
    v = version("g", "v", "Game")
    with pytest.raises(ValueError, match="Duplicate version"):
        MatchCatalog((v, v))
    with pytest.raises(ValueError, match="Conflicting title"):
        MatchCatalog((v, version("g", "other", "Different")))
    with pytest.raises(ValueError, match="Alias owner"):
        MatchCatalog((v,), (ScopedAlias("unknown", "Old"),))
    with pytest.raises(ValueError, match="cross-platform"):
        MatchCatalog((v,), packages=(PackageName("p", "Pack", "PSP", ("v",)),))
    with pytest.raises(ValueError, match="missing"):
        MatchCatalog((v,), packages=(PackageName("p", "Pack", "PS2", ("unknown",)),))


@pytest.mark.parametrize("change", [
    {"complete": False}, {"issues": ("error",)},
])
def test_incomplete_inventory_cannot_be_matched(change):
    with pytest.raises(ValueError, match="Complete reviewable"):
        match_archive_inventory(replace(inventory("Game.iso"), **change),
                                MatchCatalog(()), platform="PS2")


@pytest.mark.parametrize("change", [
    {"observed_path": "D:\\Outside\\Game.iso"},
    {"location": ArchiveLocation(VOLUME, "Archive\\Different.iso")},
    {"size_bytes": -1}, {"file_id": ""}, {"modified_token": ""},
])
def test_invalid_candidate_refused(change):
    row = replace(evidence("Game.iso"), **change)
    with pytest.raises(ValueError):
        match_archive_inventory(replace(inventory("Game.iso"), candidates=(row,)),
                                MatchCatalog(()), platform="PS2")


def test_duplicate_path_refused_and_same_identity_different_paths_retained():
    row = evidence("Game.iso")
    with pytest.raises(ValueError, match="duplicated"):
        match_archive_inventory(replace(inventory("Game.iso"), candidates=(row, row)),
                                MatchCatalog(()), platform="PS2")
    result = match_archive_inventory(
        replace(inventory("Game.iso", "Game.zip"), candidates=(row, evidence("Game.zip"))),
        MatchCatalog((version("g", "v", "Game"),)), platform="PS2")
    assert len(result.matches) == 2
    assert result.matches[0].archive.physical_identity_candidate == result.matches[1].archive.physical_identity_candidate
    assert all(m.requires_review and not hasattr(m, "verified") for m in result.matches)


def test_deterministic_sorted_report_preserves_original_evidence():
    original = inventory("Z.iso", "A.iso")
    catalog = MatchCatalog((version("g2", "v2", "A"), version("g1", "v1", "A")))
    report = match_archive_inventory(original, catalog, platform="PS2")
    assert [m.filename for m in report.matches] == ["A.iso", "Z.iso"]
    assert [s.target.target_id for s in report.matches[0].suggestions] == ["v1", "v2"]
    assert report.matches[0].archive is original.candidates[1]
    assert report.matches[1].status == "unmatched"
