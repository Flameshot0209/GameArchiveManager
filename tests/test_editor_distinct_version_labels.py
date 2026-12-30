"""One-sided console/edition metadata stays attached to its original game ID."""
from __future__ import annotations

from hashlib import sha256

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_demo import _demo_database
from game_archive_manager.library.game_evidence import (
    GameEvidence,
    GameVersionEvidence,
    describe_game_differences,
    read_game_evidence_pair,
)


def make_game(gid, versions):
    return GameEvidence(
        gid,
        "Example",
        tuple(GameVersionEvidence(*row) for row in versions),
        (),
    )


def test_same_console_different_editions_keep_both_version_ids():
    a = make_game("a", [("a_standard", "PS3", "Standard")])
    b = make_game("b", [("b_complete", "PS3", "Complete")])
    report = describe_game_differences(a, b)
    assert "Shared console labels: PS3" in report
    assert "Platform + edition labels present on both IDs: 0" in report
    assert "Platform + edition labels only on Game A: 1" in report
    assert "Platform + edition labels only on Game B: 1" in report
    assert "ps3 / standard: Game A version IDs [a_standard]" in report
    assert "ps3 / complete: Game B version IDs [b_complete]" in report
    assert "Do not merge, transfer or remove" in report


def test_one_sided_version_groups_preserve_duplicate_ids_and_casefold():
    a = make_game("a", [
        ("a1", "DS", ""),
        ("a2", "ds", ""),
        ("a3", "Wii", ""),
    ])
    b = make_game("b", [("b1", "DS", "")])
    report = describe_game_differences(a, b)
    assert "Platform + edition labels present on both IDs: 1" in report
    assert "Game A version IDs [a1, a2]; Game B version IDs [b1]" in report
    assert "Platform + edition labels only on Game A: 1" in report
    assert "wii / (standard/unspecified edition): Game A version IDs [a3]" in report
    assert "Platform + edition labels only on Game B: 0" in report
    assert "Game B version IDs [a3]" not in report


def test_no_versions_reports_zero_one_sided_labels():
    report = describe_game_differences(make_game("a", []), make_game("b", []))
    assert "Platform + edition labels present on both IDs: 0" in report
    assert "Platform + edition labels only on Game A: 0" in report
    assert "Platform + edition labels only on Game B: 0" in report


def test_sqlite_sonic_comparison_is_readonly_and_shows_wii_only(tmp_path):
    source = tmp_path / "synthetic.sqlite3"
    _demo_database(source)
    other_id = LibraryDatabase(source).create_game("Sonic Colours", "DS")
    before = sha256(source.read_bytes()).hexdigest()
    a, b = read_game_evidence_pair(source, ("demo_sonic", other_id))
    report = describe_game_differences(a, b)
    assert "Game A version IDs [sonic_ds]" in report
    assert "Platform + edition labels only on Game A: 1" in report
    assert "Game A version IDs [sonic_wii]" in report
    assert "Platform + edition labels only on Game B: 0" in report
    assert sha256(source.read_bytes()).hexdigest() == before
