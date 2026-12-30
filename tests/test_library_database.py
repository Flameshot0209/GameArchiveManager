"""Independent Master Library database regression tests."""

import sqlite3

import pytest

from game_archive_manager.library.database import LibraryDatabase


@pytest.fixture
def library(tmp_path):
    db = LibraryDatabase(tmp_path / "library.sqlite3")
    db.initialize()
    return db


def test_empty_database(library):
    assert library.list_games() == []


def test_game_persists_after_reopening(tmp_path):
    path = tmp_path / "library.sqlite3"

    first = LibraryDatabase(path)
    first.initialize()
    game_id = first.create_game("Example Game", "PS2")

    reopened = LibraryDatabase(path)
    reopened.initialize()

    assert reopened.list_games() == [
        {
            "id": game_id,
            "title": "Example Game",
            "preferred_platform": "PS2",
        }
    ]


def test_additional_console_version(library):
    game_id = library.create_game("Example Game", "PS2")
    library.add_version(game_id, "GameCube")

    versions = library.list_versions(game_id)

    assert len(versions) == 2
    assert library.list_games()[0]["preferred_platform"] == "PS2"


def test_change_preferred_version(library):
    game_id = library.create_game("Example Game", "PS2")
    new_version = library.add_version(game_id, "GameCube")

    library.set_preferred_version(game_id, new_version)

    assert library.list_games()[0]["preferred_platform"] == "GameCube"
    assert sum(
        version["is_preferred"]
        for version in library.list_versions(game_id)
    ) == 1


def test_identical_titles_are_not_automatically_merged(library):
    library.create_game("Example Game", "PS2")
    library.create_game("Example Game", "PSP")

    assert len(library.list_games()) == 2


def test_wrong_game_version_is_rejected(library):
    first = library.create_game("First Game", "PS2")
    second = library.create_game("Second Game", "PSP")
    unrelated_version = library.list_versions(second)[0]["id"]

    with pytest.raises(ValueError):
        library.set_preferred_version(first, unrelated_version)

    assert library.list_games()[0]["preferred_platform"] == "PS2"


def test_blank_game_title_is_rejected(library):
    with pytest.raises(ValueError):
        library.create_game("   ", "PS2")

    assert library.list_games() == []


def test_newer_database_version_is_protected(tmp_path):
    path = tmp_path / "future.sqlite3"

    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA user_version = 999")

    database = LibraryDatabase(path)

    with pytest.raises(RuntimeError):
        database.initialize()