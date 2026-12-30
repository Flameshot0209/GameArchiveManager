"""Regression tests for the physical collection module."""

import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.physical import PhysicalCollection


@pytest.fixture
def collection(tmp_path):
    path = tmp_path / "library.sqlite3"

    library = LibraryDatabase(path)
    library.initialize()

    physical = PhysicalCollection(path)
    physical.initialize()

    return library, physical, path


def test_empty_collection(collection):
    _, physical, _ = collection
    assert physical.list_collection() == []


def test_copies_persist_after_reopening(collection):
    library, physical, path = collection

    game_id = library.create_game("Example Game", "PS2")
    version_id = library.list_versions(game_id)[0]["id"]

    physical.set_copies(version_id, "Me", 2)

    reopened = PhysicalCollection(path)

    assert reopened.total_copies(version_id) == 2


def test_multiple_owners(collection):
    library, physical, _ = collection

    game_id = library.create_game("Example Game", "PS2")
    version_id = library.list_versions(game_id)[0]["id"]

    physical.set_copies(version_id, "Me", 2)
    physical.set_copies(version_id, "Papi", 1)

    assert physical.total_copies(version_id) == 3
    assert len(physical.list_copies(version_id)) == 2


def test_updating_quantity_does_not_add_duplicates(collection):
    library, physical, _ = collection

    game_id = library.create_game("Example Game", "PS2")
    version_id = library.list_versions(game_id)[0]["id"]

    physical.set_copies(version_id, "Me", 2)
    physical.set_copies(version_id, "Me", 4)

    assert physical.total_copies(version_id) == 4
    assert len(physical.list_copies(version_id)) == 1


def test_zero_removes_only_selected_owner(collection):
    library, physical, _ = collection

    game_id = library.create_game("Example Game", "PS2")
    version_id = library.list_versions(game_id)[0]["id"]

    physical.set_copies(version_id, "Me", 2)
    physical.set_copies(version_id, "Papi", 1)
    physical.set_copies(version_id, "Me", 0)

    assert physical.list_copies(version_id) == [
        {"owner": "Papi", "quantity": 1}
    ]


def test_console_versions_have_independent_copies(collection):
    library, physical, _ = collection

    game_id = library.create_game("Example Game", "PS2")
    ps2_version = library.list_versions(game_id)[0]["id"]
    gamecube_version = library.add_version(game_id, "GameCube")

    physical.set_copies(ps2_version, "Me", 2)
    physical.set_copies(gamecube_version, "Me", 1)

    assert physical.total_copies(ps2_version) == 2
    assert physical.total_copies(gamecube_version) == 1


def test_identical_titles_remain_separate(collection):
    library, physical, _ = collection

    first = library.create_game("Example Game", "PS2")
    second = library.create_game("Example Game", "PSP")

    first_version = library.list_versions(first)[0]["id"]
    second_version = library.list_versions(second)[0]["id"]

    physical.set_copies(first_version, "Me", 1)
    physical.set_copies(second_version, "Me", 3)

    assert len(physical.list_collection()) == 2
    assert physical.total_copies(first_version) == 1
    assert physical.total_copies(second_version) == 3


@pytest.mark.parametrize("quantity", [-1, 1.5, True, "3"])
def test_invalid_quantities_are_rejected(collection, quantity):
    library, physical, _ = collection

    game_id = library.create_game("Example Game", "PS2")
    version_id = library.list_versions(game_id)[0]["id"]

    with pytest.raises(ValueError):
        physical.set_copies(version_id, "Me", quantity)

    assert physical.total_copies(version_id) == 0


def test_nonexistent_game_version_is_rejected(collection):
    _, physical, _ = collection

    with pytest.raises(ValueError):
        physical.set_copies("missing-version", "Me", 1)


def test_owner_names_are_case_insensitive(collection):
    library, physical, _ = collection

    game_id = library.create_game("Example Game", "PS2")
    version_id = library.list_versions(game_id)[0]["id"]

    physical.set_copies(version_id, "Papi", 2)
    physical.set_copies(version_id, "papi", 3)

    assert physical.total_copies(version_id) == 3
    assert len(physical.list_copies(version_id)) == 1


def test_module_initialization_can_repeat(collection):
    _, physical, _ = collection

    physical.initialize()
    physical.initialize()

    assert physical.list_collection() == []


def test_original_library_remains_unchanged(collection):
    library, physical, _ = collection

    game_id = library.create_game("Example Game", "PS2")
    version_id = library.list_versions(game_id)[0]["id"]

    physical.set_copies(version_id, "Me", 2)

    assert library.list_games()[0]["title"] == "Example Game"
    assert library.list_games()[0]["preferred_platform"] == "PS2"
    assert library.list_versions(game_id)[0]["is_preferred"] == 1