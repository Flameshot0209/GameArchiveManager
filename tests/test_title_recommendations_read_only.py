"""Real adapter snapshots remain unchanged during recommendation-only scans."""

from __future__ import annotations

import builtins
from copy import deepcopy
from pathlib import Path
import sqlite3

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.grid_adapter import LibraryGridAdapter
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.title_recommendations import scan_titles


def test_scan_of_adapter_snapshot_never_opens_database_or_archive_files(tmp_path, monkeypatch):
    database = tmp_path / "disposable.sqlite3"
    core = LibraryDatabase(database)
    core.initialize()
    physical = PhysicalCollection(database)
    physical.initialize()
    digital = DigitalArchive(database)
    digital.initialize()
    first = core.create_game("Example Adventure (PS2 version)", "PS2")
    second = core.create_game("Example Adventure", "PS3")
    first_version = core.list_versions(first)[0]["id"]
    physical.set_copies(first_version, "Fixture Owner", 2)
    payload = tmp_path / "synthetic-content.bin"
    payload.write_bytes(b"synthetic verification fixture; not a game archive")
    digital.verify_file(first_version, payload)
    snapshot = LibraryGridAdapter(database).load()
    original_snapshot = deepcopy(snapshot)
    original_database = database.read_bytes()
    original_payload = payload.read_bytes()
    original_history = digital.history(first_version)

    def forbidden_io(*args, **kwargs):
        raise AssertionError("A title-recommendation scan must consume its snapshot without I/O")

    # The adapter was intentionally called before this boundary. The engine
    # must not reopen SQLite, inspect verification file paths or call writers.
    with monkeypatch.context() as isolation:
        isolation.setattr(sqlite3, "connect", forbidden_io)
        isolation.setattr(builtins, "open", forbidden_io)
        isolation.setattr(Path, "open", forbidden_io)
        isolation.setattr(Path, "stat", forbidden_io)
        isolation.setattr(LibraryDatabase, "create_game", forbidden_io)
        isolation.setattr(LibraryDatabase, "add_version", forbidden_io)
        isolation.setattr(PhysicalCollection, "set_copies", forbidden_io)
        isolation.setattr(DigitalArchive, "verify_file", forbidden_io)
        report = scan_titles(snapshot)

    assert report.complete
    assert any(set(item.game_ids) == {first, second} for item in report.recommendations)
    assert all(item.requires_confirmation for item in report.recommendations)
    originals = {game["id"]: game for game in original_snapshot}
    for suggestion in report.recommendations:
        for game in suggestion.games:
            assert game.title == originals[game.game_id]["title"]
            assert {(version.version_id, version.platform, version.edition)
                    for version in game.versions} == {
                        (version["id"], version["platform"], version["edition"])
                        for version in originals[game.game_id]["versions"]}
    assert snapshot == original_snapshot
    assert database.read_bytes() == original_database
    assert payload.read_bytes() == original_payload
    assert digital.history(first_version) == original_history
    assert physical.total_copies(first_version) == 2
    assert LibraryGridAdapter(database).load() == original_snapshot


def test_supplied_separate_decision_does_not_persist_or_modify_library(tmp_path):
    database = tmp_path / "disposable.sqlite3"
    core = LibraryDatabase(database)
    core.initialize()
    first = core.create_game("Example Adventure (PS2 version)", "PS2")
    second = core.create_game("Example Adventure", "PS3")
    snapshot = LibraryGridAdapter(database).load()
    before = database.read_bytes()

    suppressed = scan_titles(snapshot, confirmed_separate=((second, first),))
    assert not any(len(item.game_ids) == 2 for item in suppressed.recommendations)
    assert any(item.game_ids == (first,) for item in suppressed.recommendations)
    # Without caller-supplied context, another scan still proposes the pair:
    # this component does not claim to implement persistent Keep Separate.
    fresh = scan_titles(snapshot)
    assert any(set(item.game_ids) == {first, second} for item in fresh.recommendations)
    assert database.read_bytes() == before


def test_confirmed_separation_does_not_hide_a_third_game():
    snapshot = [
        {"id": game_id, "title": "Example Adventure", "versions": [
            {"id": version_id, "platform": platform, "edition": ""}]}
        for game_id, version_id, platform in [
            ("g1", "v1", "PS2"), ("g2", "v2", "PS3"), ("g3", "v3", "PS4")]
    ]
    original = deepcopy(snapshot)
    report = scan_titles(snapshot, confirmed_separate=(("g2", "g1"),))
    pairs = {frozenset(item.game_ids) for item in report.recommendations
             if len(item.game_ids) == 2}
    assert frozenset(("g1", "g2")) not in pairs
    assert frozenset(("g1", "g3")) in pairs
    assert frozenset(("g2", "g3")) in pairs
    assert report.complete
    assert snapshot == original
