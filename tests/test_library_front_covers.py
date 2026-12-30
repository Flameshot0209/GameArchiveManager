"""Front-cover list presentation with in-memory synthetic artwork only."""
from copy import deepcopy

import pytest
from PySide6.QtCore import Qt, QSize, QPoint
from PySide6.QtGui import QColor, QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from game_archive_manager.library.front_cover_art import FrontCoverArt
from game_archive_manager.library.grid_view import MasterLibraryGrid, HEADERS
from game_archive_manager.library.grid_preview import DEMO_GAMES, demo_front_covers
from game_archive_manager.library.grid_theme import ColorPillDelegate
from game_archive_manager.library.connected_view import ConnectedLibraryPanel
from game_archive_manager.library.database import LibraryDatabase


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def grid(qapp):
    widget = MasterLibraryGrid()
    yield widget
    widget.close()


def solid(color):
    image = QPixmap(120, 180)
    image.fill(QColor(color))
    return image


def color(icon):
    return icon.pixmap(QSize(36, 54)).toImage().pixelColor(0, 0).name()


def test_native_cover_toggle_expand_collapse(qapp, grid):
    grid.resize(1100, 670)
    grid.set_library(DEMO_GAMES, front_covers=demo_front_covers())
    grid.show()
    qapp.processEvents()
    parent = grid.tree.topLevelItem(0)
    assert grid.cover_toggle.isVisible() and not grid.cover_toggle.isChecked()
    assert parent.icon(0).isNull() and grid.tree.uniformRowHeights()
    compact = grid.tree.visualItemRect(parent).height()
    QTest.mouseClick(grid.cover_toggle, Qt.MouseButton.LeftButton,
                     pos=QPoint(8, grid.cover_toggle.height() // 2))
    qapp.processEvents()
    assert grid.cover_toggle.isChecked() and not grid.tree.uniformRowHeights()
    assert color(parent.icon(0)) == "#274a79"
    assert grid.tree.visualItemRect(parent).height() > compact
    # Keyboard expansion exercises the actual QTreeWidget signal path.
    grid.tree.setCurrentItem(parent)
    grid.tree.setFocus()
    QTest.keyClick(grid.tree, Qt.Key.Key_Right)
    qapp.processEvents()
    assert parent.isExpanded() and parent.icon(0).isNull()
    assert color(parent.child(0).icon(0)) == "#274a79"
    assert color(parent.child(1).icon(0)) == "#59417b"
    assert grid.tree.visualItemRect(parent.child(0)).height() > compact
    QTest.keyClick(grid.tree, Qt.Key.Key_Left)
    qapp.processEvents()
    assert not parent.isExpanded()
    assert color(parent.icon(0)) == "#274a79"
    QTest.mouseClick(grid.cover_toggle, Qt.MouseButton.LeftButton,
                     pos=QPoint(8, grid.cover_toggle.height() // 2))
    qapp.processEvents()
    assert parent.icon(0).isNull() and parent.child(0).icon(0).isNull()
    assert grid.tree.uniformRowHeights()
    assert grid.tree.visualItemRect(parent).height() == compact


def test_columns_badges_status_tooltips_and_selection_unchanged(grid):
    records = deepcopy(DEMO_GAMES)
    grid.set_library(records, front_covers=demo_front_covers())
    parent = grid.tree.topLevelItem(0)
    child = parent.child(0)
    values = [tuple(item.text(i) for i in range(len(HEADERS))) for item in (parent, child)]
    grid.tree.setCurrentItem(child)
    grid.cover_toggle.setChecked(True)
    parent.setExpanded(True)
    assert grid.tree.columnCount() == len(HEADERS) == 6
    assert HEADERS[-1] == "Collections"
    assert tuple(grid.tree.headerItem().text(i) for i in range(len(HEADERS))) == HEADERS
    assert isinstance(grid.tree.itemDelegateForColumn(1), ColorPillDelegate)
    assert isinstance(grid.tree.itemDelegateForColumn(2), ColorPillDelegate)
    assert [tuple(item.text(i) for i in range(len(HEADERS))) for item in (parent, child)] == values
    assert "spreadsheet" in child.toolTip(2)
    assert child.data(0, Qt.ItemDataRole.UserRole) == "demo-v1"
    assert grid.tree.currentItem() is child
    assert records == DEMO_GAMES
    assert all(child.icon(i).isNull() for i in range(1, len(HEADERS)))


def test_same_console_editions_use_exact_preferred_version(grid):
    games = [{"id":"g", "title":"Quest", "preferred_platform":"Wii", "versions":[
        {"id":"edition-a","platform":"Wii","edition":"Standard","is_preferred":False},
        {"id":"edition-b","platform":"Wii","edition":"Deluxe","is_preferred":True},
    ]}]
    covers = {"edition-a":solid("red"),"edition-b":solid("blue")}
    grid.set_library(games, front_covers=covers)
    grid.cover_toggle.setChecked(True)
    parent = grid.tree.topLevelItem(0)
    assert color(parent.icon(0)) == "#0000ff"
    parent.setExpanded(True)
    assert parent.icon(0).isNull()
    assert color(parent.child(0).icon(0)) == "#ff0000"
    assert color(parent.child(1).icon(0)) == "#0000ff"
    assert parent.child(1).text(0) == "Wii — Deluxe"


@pytest.mark.parametrize("preferred", [(False,False),(True,True)])
def test_missing_or_ambiguous_preference_does_not_guess(grid, preferred):
    games = deepcopy(DEMO_GAMES[:1])
    for v, flag in zip(games[0]["versions"], preferred):
        v["is_preferred"] = flag
    grid.set_library(games, front_covers=demo_front_covers())
    grid.cover_toggle.setChecked(True)
    parent = grid.tree.topLevelItem(0)
    assert color(parent.icon(0)) == color(FrontCoverArt().icon(None))
    parent.setExpanded(True)
    assert color(parent.child(0).icon(0)) == "#274a79"


def test_missing_art_never_borrows_other_version(grid):
    grid.set_library(DEMO_GAMES, front_covers={"demo-v2":solid("red")})
    grid.cover_toggle.setChecked(True)
    parent = grid.tree.topLevelItem(0)
    assert color(parent.icon(0)) == color(FrontCoverArt().icon(None))
    parent.setExpanded(True)
    assert color(parent.child(0).icon(0)) == color(FrontCoverArt().icon(None))
    assert color(parent.child(1).icon(0)) == "#ff0000"


def test_search_expands_and_hides_parent_cover(grid):
    grid.set_library(DEMO_GAMES, front_covers=demo_front_covers())
    grid.cover_toggle.setChecked(True)
    grid.search.setText("GameCube")
    parent = grid.tree.topLevelItem(0)
    assert parent.isExpanded() and parent.icon(0).isNull()
    assert not parent.isHidden() and grid.tree.topLevelItem(1).isHidden()
    grid.search.clear()
    parent.setExpanded(False)
    assert color(parent.icon(0)) == "#274a79"


def test_replace_art_and_library_without_leaking_previous_mapping(grid):
    grid.set_library(DEMO_GAMES, front_covers=demo_front_covers())
    grid.cover_toggle.setChecked(True)
    parent = grid.tree.topLevelItem(0)
    grid.set_front_covers({"demo-v1":solid("green")})
    assert color(parent.icon(0)) == "#008000"
    grid.set_library(DEMO_GAMES)
    assert color(grid.tree.topLevelItem(0).icon(0)) == color(FrontCoverArt().icon(None))
    grid.set_library([])
    assert grid.tree.topLevelItemCount() == 0 and not grid.empty_message.isHidden()


def test_artwork_snapshot_and_placeholder_are_independent(qapp):
    supplied = solid("red")
    art = FrontCoverArt({"exact":supplied, "null":QPixmap()})
    supplied.fill(QColor("blue"))
    result = art.pixmap("exact")
    result.fill(QColor("green"))
    assert art.pixmap("exact").toImage().pixelColor(0,0).name() == "#ff0000"
    missing = art.pixmap("missing")
    missing.fill(QColor("red"))
    assert not art.has_cover("null") and not art.has_cover("EXACT")
    assert art.pixmap("missing").toImage().pixelColor(0,0).name() != "#ff0000"


@pytest.mark.parametrize("bad", [{"v":"file.png"}, {"":None}, ["v"]])
def test_invalid_artwork_mapping_refused_before_replacing_grid(grid, bad):
    grid.set_library(DEMO_GAMES, front_covers=demo_front_covers())
    grid.cover_toggle.setChecked(True)
    with pytest.raises(TypeError):
        grid.set_library([], front_covers=bad)
    assert grid.tree.topLevelItemCount() == 3
    assert color(grid.tree.topLevelItem(0).icon(0)) == "#274a79"


def test_connected_library_stays_read_only_and_clears_old_art(qapp, tmp_path):
    path = tmp_path / "library.sqlite3"
    lib = LibraryDatabase(path)
    lib.initialize()
    gid = lib.create_game("Sample Quest", "PS2")
    vid = lib.list_versions(gid)[0]["id"]
    original = path.read_bytes()
    panel = ConnectedLibraryPanel(development_path=tmp_path / "unused.sqlite3")
    try:
        assert panel.open_database(path)
        panel.grid.set_front_covers({vid:solid("red")})
        panel.grid.cover_toggle.setChecked(True)
        parent = panel.grid.tree.topLevelItem(0)
        assert color(parent.icon(0)) == "#ff0000"
        parent.setExpanded(True)
        panel.grid.search.setText("PS2")
        assert path.read_bytes() == original
        assert panel.refresh()
        parent = panel.grid.tree.topLevelItem(0)
        assert parent.isExpanded() and parent.icon(0).isNull()
        assert color(parent.child(0).icon(0)) == color(FrontCoverArt().icon(None))
        assert path.read_bytes() == original
    finally:
        panel.close()
