"""Synthetic tile/list integration and native interaction acceptance."""
from copy import deepcopy

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtTest import QTest

from game_archive_manager.library.grid_view import MasterLibraryGrid
from game_archive_manager.library.grid_preview import DEMO_GAMES, demo_front_covers
from game_archive_manager.library.tile_view import (
    MasterLibraryTiles, LibraryTileDelegate, _GAME, _PREFERRED, _LINES, _COVER,
)
from game_archive_manager.library.front_cover_art import FrontCoverArt
from game_archive_manager.library.connected_view import ConnectedLibraryPanel
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.digital import DigitalArchive
from test_library_front_covers import qapp, grid, solid, color


def pixel(item):
    return item.data(_COVER).toImage().pixelColor(0, 0).name()


def placeholder():
    return FrontCoverArt().pixmap(None).toImage().pixelColor(0, 0).name()


def test_native_list_tile_switch_preserves_search_and_expansion(qapp, grid):
    original = deepcopy(DEMO_GAMES)
    grid.set_library(DEMO_GAMES, front_covers=demo_front_covers())
    grid.resize(1100, 720)
    grid.show()
    qapp.processEvents()
    parent = grid.tree.topLevelItem(0)
    grid.cover_toggle.setChecked(True)
    parent.setExpanded(True)
    grid.tree.setCurrentItem(parent.child(1))
    grid.search.setText("GameCube")
    assert grid.tree.isVisible() and not grid.tiles.isVisible()
    grid.view_selector.setFocus()
    QTest.keyClick(grid.view_selector, Qt.Key.Key_Down)
    qapp.processEvents()
    assert grid.tiles.isVisible() and not grid.tree.isVisible()
    assert grid.view_selector.currentText() == "Tile View"
    assert not grid.cover_toggle.isVisible()
    assert grid.tiles.count() == 3
    tile = grid.tiles.item(0)
    assert not tile.isHidden() and grid.tiles.item(1).isHidden()
    assert tile.data(_GAME) == "demo-01"
    assert tile.data(_PREFERRED) == "demo-v1"
    assert pixel(tile) == "#274a79"
    assert grid.tiles.visualItemRect(tile).isValid()
    # Exercise actual on-screen painting and item selection.
    assert not grid.tiles.viewport().grab().isNull()
    QTest.mouseClick(grid.tiles.viewport(), Qt.MouseButton.LeftButton,
                     pos=grid.tiles.visualItemRect(tile).center())
    assert grid.tiles.currentItem() is tile
    grid.view_selector.setFocus()
    QTest.keyClick(grid.view_selector, Qt.Key.Key_Up)
    qapp.processEvents()
    assert grid.tree.isVisible() and grid.cover_toggle.isVisible()
    assert grid.cover_toggle.isChecked() and parent.isExpanded()
    assert grid.tree.currentItem() is parent.child(1)
    assert grid.search.text() == "GameCube"
    assert parent.icon(0).isNull()
    assert DEMO_GAMES == original


def test_one_tile_per_logical_id_not_title_or_version(grid):
    games = deepcopy(DEMO_GAMES[:1])
    duplicate = deepcopy(games[0])
    duplicate["id"] = "another-game"
    duplicate["versions"][0]["id"] = "another-version"
    duplicate["versions"][1]["id"] = "another-version-2"
    games.append(duplicate)
    grid.set_library(games, front_covers=demo_front_covers())
    assert grid.tiles.count() == 2 and grid.tree.topLevelItemCount() == 2
    assert [grid.tiles.item(i).data(_GAME) for i in range(2)] == ["demo-01", "another-game"]
    assert pixel(grid.tiles.item(0)) == "#274a79"
    assert pixel(grid.tiles.item(1)) == placeholder()


def test_exact_preferred_edition_and_shared_art_provider(grid):
    games = [{"id":"g", "title":"Quest", "preferred_platform":"Wii", "versions":[
        {"id":"v1","platform":"Wii","edition":"Standard","is_preferred":False},
        {"id":"v2","platform":"Wii","edition":"Deluxe","is_preferred":True},
    ]}]
    original = deepcopy(games)
    grid.set_library(games, front_covers={"v1":solid("red"),"v2":solid("blue")})
    grid.cover_toggle.setChecked(True)
    tile = grid.tiles.item(0)
    parent = grid.tree.topLevelItem(0)
    assert grid.tiles._art is grid._front_covers
    assert tile.data(_PREFERRED) == "v2"
    assert tile.data(_LINES)[0] == "Preferred: Wii — Deluxe"
    assert pixel(tile) == color(parent.icon(0)) == "#0000ff"
    grid.set_front_covers({"v2":solid("green")})
    assert grid.tiles._art is grid._front_covers
    assert pixel(tile) == color(parent.icon(0)) == "#008000"
    assert games == original


@pytest.mark.parametrize("flags", [(False,False), (True,True)])
def test_ambiguous_preferred_art_never_guessed(grid, flags):
    games = deepcopy(DEMO_GAMES[:1])
    for version, flag in zip(games[0]["versions"], flags):
        version["is_preferred"] = flag
    grid.set_library(games, front_covers=demo_front_covers())
    tile = grid.tiles.item(0)
    assert tile.data(_PREFERRED) is None
    assert tile.data(_LINES)[0] == "Preferred: not established"
    assert pixel(tile) == placeholder()


def test_missing_art_and_zero_version_game(grid):
    grid.set_library([*DEMO_GAMES, {"id":"empty","title":"Empty","versions":[]}],
                     front_covers={"demo-v2":solid("red")})
    assert pixel(grid.tiles.item(0)) == placeholder()
    assert pixel(grid.tiles.item(2)) == placeholder()
    tile = grid.tiles.item(3)
    assert tile.data(_PREFERRED) is None
    assert tile.data(_LINES)[1] == "Not archived"
    assert tile.data(_LINES)[3] == "Physical copies: 0"


def test_evidence_and_ownership_are_truthful_and_tooltips_safe(grid):
    games = deepcopy(DEMO_GAMES[:1])
    game = games[0]
    game["title"] = "<b>Literal game</b>"
    game["versions"][0]["physical_owners"] = [{"owner":"<Owner>", "quantity":2}]
    game["versions"][1].update(verified=True, origin="application",
                               physical_owners=[{"owner":"<Owner>","quantity":1}])
    game["versions"].append({"id":"unknown","platform":"DS","verified":True})
    grid.set_library(games)
    tile = grid.tiles.item(0)
    lines = tile.data(_LINES)
    assert lines[1] == "3/3 recorded verified"
    assert lines[2] == "Imported: 1  App: 1  Other: 1"
    assert lines[3] == "Physical copies: 3"
    assert lines[4] == "Owners: <Owner>: 3"
    assert "&lt;b&gt;Literal game&lt;/b&gt;" in tile.toolTip()
    assert "&lt;Owner&gt;" in tile.toolTip()
    assert "Imported verification (spreadsheet record)" in tile.toolTip()
    assert "Application verification (recorded check)" in tile.toolTip()
    assert "origin unknown" in tile.toolTip()
    assert "not a current file or hash check" in tile.toolTip()
    assert "location" not in tile.toolTip()
    assert "3/3 recorded verified" in tile.data(Qt.ItemDataRole.AccessibleTextRole)


@pytest.mark.parametrize("query", ["GameCube", "racing", "Preferred", "missing", ""])
def test_search_parity_between_presentations(grid, query):
    grid.set_library(DEMO_GAMES)
    grid.search.setText(query)
    assert [grid.tree.topLevelItem(i).isHidden() for i in range(3)] == [
        grid.tiles.item(i).isHidden() for i in range(3)]


def test_reload_replaces_art_and_records_in_both_views(grid):
    grid.set_library(DEMO_GAMES, front_covers=demo_front_covers())
    grid.view_selector.setCurrentIndex(1)
    grid.set_library(DEMO_GAMES[:1])
    assert grid.tiles.count() == 1 and grid.tree.topLevelItemCount() == 1
    assert pixel(grid.tiles.item(0)) == placeholder()
    assert grid.view_selector.currentText() == "Tile View"
    grid.set_library([])
    assert grid.tiles.count() == 0 and not grid.empty_message.isHidden()


def test_tile_model_resizes_and_scrolls_without_per_game_widgets(qapp):
    tiles = MasterLibraryTiles()
    try:
        games = [{"id":f"game-{i}", "title":f"Game {i}", "versions":[]} for i in range(1200)]
        tiles.set_library(games, FrontCoverArt())
        tiles.resize(680, 450)
        tiles.show()
        qapp.processEvents()
        assert tiles.count() == 1200
        assert isinstance(tiles.itemDelegate(), LibraryTileDelegate)
        assert tiles.visualItemRect(tiles.item(1)).x() > tiles.visualItemRect(tiles.item(0)).x()
        assert tiles.verticalScrollBar().maximum() > 0
        assert tiles.itemWidget(tiles.item(0)) is None
        tiles.resize(184, 450)
        qapp.processEvents()
        assert tiles.gridSize().width() <= tiles.viewport().width()
        assert tiles.visualItemRect(tiles.item(1)).y() > tiles.visualItemRect(tiles.item(0)).y()
        assert tiles.visualItemRect(tiles.item(0)).width() <= tiles.viewport().width()
    finally:
        tiles.close()


def test_connected_tiles_and_refresh_are_read_only(qapp, tmp_path):
    path = tmp_path / "library.sqlite3"
    lib = LibraryDatabase(path)
    lib.initialize()
    gid = lib.create_game("Sample Quest", "DS")
    vid = lib.list_versions(gid)[0]["id"]
    PhysicalCollection(path).initialize()
    PhysicalCollection(path).set_copies(vid, "Owner", 2)
    DigitalArchive(path).initialize()
    DigitalArchive(path).mark_imported_verified(vid)
    raw = path.read_bytes()
    panel = ConnectedLibraryPanel(development_path=tmp_path / "unused.sqlite3")
    try:
        assert panel.open_database(path)
        panel.grid.set_front_covers({vid:solid("red")})
        panel.grid.view_selector.setCurrentIndex(1)
        tile = panel.grid.tiles.item(0)
        assert tile.data(_GAME) == gid and tile.data(_PREFERRED) == vid
        assert tile.data(_LINES)[1:4] == ("1/1 recorded verified", "Imported: 1  App: 0  Other: 0", "Physical copies: 2")
        assert "Owner: 2" in tile.toolTip()
        assert pixel(tile) == "#ff0000"
        panel.grid.search.setText("DS")
        assert panel.refresh()
        assert pixel(panel.grid.tiles.item(0)) == placeholder()
        assert panel.grid.view_selector.currentText() == "Tile View"
        assert path.read_bytes() == raw
    finally:
        panel.close()
