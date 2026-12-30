"""Isolated read-only Library GUI regression tests."""

from copy import deepcopy

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QAbstractItemView

from game_archive_manager.library.grid_view import MasterLibraryGrid
from game_archive_manager.library.grid_preview import DEMO_GAMES


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def grid(qapp):
    widget = MasterLibraryGrid()
    yield widget
    widget.close()


def test_initial_empty_state(grid):
    assert grid.tree.topLevelItemCount() == 0
    assert not grid.empty_message.isHidden()
    assert "No games" in grid.empty_message.text()


def test_populate_one_row_per_logical_game(grid):
    grid.set_library(DEMO_GAMES)
    assert grid.tree.topLevelItemCount() == 3
    assert grid.tree.topLevelItem(0).text(0) == "Example Adventure"


def test_versions_are_nested_below_parent(grid):
    grid.set_library(DEMO_GAMES)
    first = grid.tree.topLevelItem(0)
    assert first.childCount() == 2
    assert first.child(0).text(0) == "PS2"
    assert first.child(1).text(0) == "GameCube"


def test_preferred_platform_is_displayed_independently(grid):
    grid.set_library(DEMO_GAMES)
    assert grid.tree.topLevelItem(0).text(1) == "PS2"
    assert grid.tree.topLevelItem(0).child(0).text(1) == "Preferred"
    assert grid.tree.topLevelItem(0).child(1).text(1) == ""


def test_verified_status_is_per_version(grid):
    grid.set_library(DEMO_GAMES)
    first = grid.tree.topLevelItem(0)
    assert first.text(2) == "1/2 verified"
    assert first.child(0).text(2) == "Verified"
    assert first.child(1).text(2) == "Not archived"


def test_physical_counts_are_summed_but_versions_independent(grid):
    grid.set_library(DEMO_GAMES)
    first = grid.tree.topLevelItem(0)
    assert first.text(3) == "3"
    assert first.child(0).text(3) == "2"
    assert first.child(1).text(3) == "1"


def test_origin_tooltips_explain_imported_vs_application_verified(grid):
    grid.set_library(DEMO_GAMES)
    assert "spreadsheet" in grid.tree.topLevelItem(0).child(0).toolTip(2)
    assert "Game Archive Manager" in grid.tree.topLevelItem(1).child(0).toolTip(2)


def test_search_by_game_title(grid):
    grid.set_library(DEMO_GAMES)
    grid.search.setText("puzzle")
    assert grid.tree.topLevelItem(0).isHidden()
    assert not grid.tree.topLevelItem(2).isHidden()


def test_search_by_child_console(grid):
    grid.set_library(DEMO_GAMES)
    grid.search.setText("gamecube")
    assert not grid.tree.topLevelItem(0).isHidden()
    assert grid.tree.topLevelItem(1).isHidden()
    assert grid.tree.topLevelItem(0).isExpanded()


def test_clear_search_restores_rows(grid):
    grid.set_library(DEMO_GAMES)
    grid.search.setText("racing")
    grid.search.clear()
    assert all(not grid.tree.topLevelItem(i).isHidden() for i in range(3))


def test_display_cannot_edit_items(grid):
    grid.set_library(DEMO_GAMES)
    assert grid.tree.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers
    assert not (grid.tree.topLevelItem(0).flags() & Qt.ItemFlag.ItemIsEditable)


def test_source_data_not_modified(grid):
    original = deepcopy(DEMO_GAMES)
    grid.set_library(DEMO_GAMES)
    grid.search.setText("PSP")
    assert DEMO_GAMES == original


def test_user_ids_retained_for_future_adapter(grid):
    grid.set_library(DEMO_GAMES)
    assert grid.tree.topLevelItem(0).data(0, Qt.ItemDataRole.UserRole) == "demo-01"
    assert grid.tree.topLevelItem(0).child(1).data(0, Qt.ItemDataRole.UserRole) == "demo-v2"


def test_no_versions_does_not_create_child(grid):
    grid.set_library([{"id": "empty", "title": "Empty", "preferred_platform": "DS", "versions": []}])
    assert grid.tree.topLevelItem(0).childCount() == 0
    assert grid.tree.topLevelItem(0).text(2) == "Not archived"


def test_repopulation_replaces_old_rows(grid):
    grid.set_library(DEMO_GAMES)
    grid.set_library(DEMO_GAMES[:1])
    assert grid.tree.topLevelItemCount() == 1
