"""Read-only version overlap evidence is never permission to combine records."""
from __future__ import annotations

from contextlib import closing
from hashlib import sha256
import sqlite3

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_demo import _demo_database
from game_archive_manager.library.game_evidence import (
    GameEvidence, GameVersionEvidence, describe_game_differences,
    read_game_evidence_pair,
)


def game(gid, title, versions):
    return GameEvidence(
        gid, title,
        tuple(GameVersionEvidence(*version) for version in versions), (),
    )


def test_overlap_displays_each_stable_version_id_without_merge_recommendation():
    first = game("first", "Sonic Colors", [
        ("a_ds", "DS", ""),
        ("a_ds_alt", "DS", ""),
        ("a_wii", "Wii", ""),
    ])
    second = game("second", "Sonic Colours", [
        ("b_ds", "ds", ""),
        ("b_ps2", "PS2", ""),
    ])
    result = describe_game_differences(first, second)
    assert "Platform + edition labels present on both IDs: 1" in result
    assert "Game A version IDs [a_ds, a_ds_alt]" in result
    assert "Game B version IDs [b_ds]" in result
    assert "Do not merge, transfer or remove either version ID" in result
    shared = result.split("Platform + edition labels present on both IDs: 1", 1)[1].split(
        "Platform + edition labels only on Game A:", 1
    )[0]
    assert "a_wii" not in shared  # a Wii version is not a shared edition
    assert "wii / (standard/unspecified edition): Game A version IDs [a_wii]" in result
    assert "ps2 / (standard/unspecified edition): Game B version IDs [b_ps2]" in result


def test_distinct_editions_are_not_reported_as_matching():
    first = game("first", "Game A", [("v1", "PS3", "Standard")])
    second = game("second", "Game B", [("v2", "PS3", "Complete")])
    result = describe_game_differences(first, second)
    assert "Shared console labels: PS3" in result
    assert "Platform + edition labels present on both IDs: 0" in result
    shared = result.split("Platform + edition labels present on both IDs: 0", 1)[1].split(
        "Platform + edition labels only on Game A:", 1
    )[0]
    assert "Game A version IDs [v1]" not in shared
    assert "Game B version IDs [v2]" not in shared
    assert "ps3 / standard: Game A version IDs [v1]" in result
    assert "ps3 / complete: Game B version IDs [v2]" in result


def test_duplicate_identity_is_rejected():
    first = game("same", "Game", [("v1", "DS", "")])
    second = game("same", "Other", [("v2", "DS", "")])
    import pytest
    with pytest.raises(ValueError, match="distinct"):
        describe_game_differences(first, second)


def test_real_snapshot_is_readonly_and_keeps_both_sonic_game_ids(tmp_path):
    path = tmp_path / "synthetic.sqlite3"
    _demo_database(path)
    other = LibraryDatabase(path).create_game("Sonic Colours", "DS")
    before = sha256(path.read_bytes()).hexdigest()
    left, right = read_game_evidence_pair(path, ("demo_sonic", other))
    result = describe_game_differences(left, right)
    assert left.game_id == "demo_sonic" and right.game_id == other
    assert "sonic_ds" in result
    shared = result.split("Platform + edition labels present on both IDs: 1", 1)[1].split(
        "Platform + edition labels only on Game A:", 1
    )[0]
    assert "sonic_wii" not in shared
    assert "wii / (standard/unspecified edition): Game A version IDs [sonic_wii]" in result
    assert "Platform + edition labels present on both IDs: 1" in result
    assert sha256(path.read_bytes()).hexdigest() == before
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 4
