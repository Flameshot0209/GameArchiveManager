"""Exact-version cover previews, bounded badge geometry and native input."""
from copy import deepcopy

import pytest
from PySide6.QtCore import Qt, QRect, QPoint, QPointF, QEvent
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from game_archive_manager.library.tile_badges import badge_layout, cover_rect
from game_archive_manager.library.tile_view import (
    MasterLibraryTiles, _GAME, _PREFERRED, _DISPLAYED, _VERSIONS, _LINES,
    _PREVIEW_LINES, _PAGE,
)
from game_archive_manager.library.front_cover_art import FrontCoverArt
from game_archive_manager.library.grid_preview import DEMO_GAMES, demo_front_covers
from game_archive_manager.library.connected_view import ConnectedLibraryPanel
from game_archive_manager.library.database import LibraryDatabase
from test_library_front_covers import qapp, grid, solid, color
from test_library_tiles import pixel, placeholder


def game_with_versions(n):
    return {"id":"many", "title":"Many editions", "preferred_platform":"Wii",
            "versions":[{"id":f"v{i}", "platform":"Wii" if i < 2 else f"Console {i}",
                         "edition":f"Edition {i}", "is_preferred":i == 1,
                         "verified":i == 1, "origin":"import" if i == 1 else None,
                         "physical_copies":i} for i in range(n)]}


def show_grid(qapp, grid, games, covers=None):
    grid.set_library(games, front_covers=covers)
    grid.resize(1000, 720)
    grid.view_selector.setCurrentIndex(1)
    grid.show()
    qapp.processEvents()
    return grid.tiles


def regions(tiles, item):
    return tiles.badge_regions(tiles.indexFromItem(item)).regions


def badge(tiles, item, kind, vid=None):
    return next(b for b in regions(tiles, item)
                if b.kind == kind and (vid is None or b.version_id == vid))


def click(tiles, region):
    QTest.mouseClick(tiles.viewport(), Qt.MouseButton.LeftButton, pos=region.rect.center())


def move(tiles, point):
    # Deliver a real Qt mouse-move event to the viewport. QTest.mouseMove
    # depends on the OS cursor/foreground desktop on Windows and can
    # deliver no event at all in remote/headless acceptance sessions.
    # Keep the exact same hover assertions and exercise the widget's
    # event-routing path (not its internal hover state).
    target = tiles.viewport()
    event = QMouseEvent(QEvent.Type.MouseMove, QPointF(point),
                        QPointF(target.mapToGlobal(point)),
                        Qt.MouseButton.NoButton, Qt.MouseButton.NoButton,
                        Qt.KeyboardModifier.NoModifier)
    QApplication.sendEvent(target, event)
    QApplication.processEvents()


def test_native_two_badges_preview_and_preserve_saved_preference(qapp, grid):
    original = deepcopy(DEMO_GAMES)
    tiles = show_grid(qapp, grid, DEMO_GAMES, demo_front_covers())
    item = tiles.item(0)
    aggregate = item.data(_LINES)
    grid.cover_toggle.setChecked(True)
    assert [b.version_id for b in regions(tiles,item)] == ["demo-v1","demo-v2"]
    assert pixel(item) == "#274a79"
    click(tiles, badge(tiles,item,"version","demo-v2"))
    qapp.processEvents()
    assert item.data(_DISPLAYED) == "demo-v2"
    assert item.data(_PREFERRED) == "demo-v1"
    assert pixel(item) == "#59417b"
    assert item.data(_LINES) == aggregate
    assert item.data(_PREVIEW_LINES) == ("Viewing: GameCube","Not archived · Copies: 1")
    assert "saved preference unchanged" in item.toolTip()
    assert "Viewing: GameCube" in item.data(Qt.ItemDataRole.AccessibleTextRole)
    assert color(grid.tree.topLevelItem(0).icon(0)) == "#274a79"
    assert not tiles.viewport().grab().isNull()
    grid.view_selector.setCurrentIndex(0)
    grid.view_selector.setCurrentIndex(1)
    assert item.data(_DISPLAYED) == "demo-v2"
    click(tiles, badge(tiles,item,"version","demo-v1"))
    assert pixel(item) == "#274a79"
    assert item.data(_PREVIEW_LINES)[1] == "Imported verified · Copies: 2"
    assert DEMO_GAMES == original


@pytest.mark.parametrize("count", [1,2,3,5,6,8,10,11,23])
def test_badges_bounded_and_ordered(count):
    cover = cover_rect(QRect(0,0,212,418))
    ids = [f"v{i}" for i in range(count)]
    collapsed = badge_layout(cover, ids)
    if count <= 2:
        assert [b.version_id for b in collapsed.regions] == ids
    else:
        assert [b.kind for b in collapsed.regions] == ["stack"]
    seen = []
    layout = badge_layout(cover, ids, expanded=True)
    for page in range(layout.pages):
        result = badge_layout(cover, ids, expanded=True, page=page)
        if count > 2:
            assert result.regions[0].rect == collapsed.regions[0].rect
        assert all(cover.contains(b.rect) for b in result.regions)
        assert all(not a.rect.intersects(b.rect) for i,a in enumerate(result.regions)
                   for b in result.regions[i+1:])
        versions = [b for b in result.regions if b.kind == "version"]
        seen.extend(b.version_id for b in versions)
        if len(versions) > 5:
            assert versions[5].rect.right() < versions[0].rect.left()
            assert versions[5].rect.top() == versions[0].rect.top()
        if len(versions) >= 5:
            assert len({b.rect.x() for b in versions[:5]}) == 1
            assert all(a.rect.top() < b.rect.top() for a,b in zip(versions[:4],versions[1:5]))
    assert seen == ids


@pytest.mark.parametrize("width", [32,75,118])
def test_narrow_layout_has_bounded_pages(width):
    cover = QRect(0,0,width,232)
    ids = [f"v{i}" for i in range(17)]
    layout = badge_layout(cover, ids, expanded=True)
    seen = []
    for page in range(layout.pages):
        result = badge_layout(cover, ids, expanded=True, page=page)
        assert all(cover.contains(b.rect) for b in result.regions)
        seen.extend(b.version_id for b in result.regions if b.kind == "version")
    assert seen == ids


def test_native_stack_hover_pinning_and_wrapped_selection(qapp, grid):
    g = game_with_versions(8)
    tiles = show_grid(qapp, grid, [g], {"v1":solid("blue"),"v6":solid("red")})
    item = tiles.item(0)
    header = badge(tiles,item,"stack")
    assert len(regions(tiles,item)) == 1
    move(tiles, header.rect.center())
    assert tiles.is_expanded(0)
    assert [b.version_id for b in regions(tiles,item) if b.kind=="version"] == [
        "v1","v0","v2","v3","v4","v5","v6","v7"]
    target = badge(tiles,item,"version","v6")
    move(tiles, target.rect.center())
    assert tiles.is_expanded(0)
    click(tiles,target)
    assert item.data(_DISPLAYED) == "v6" and item.data(_PREFERRED) == "v1"
    assert pixel(item) == "#ff0000"
    QApplication.sendEvent(tiles.viewport(), QEvent(QEvent.Type.Leave))
    assert not tiles.is_expanded(0)
    click(tiles,header)
    QApplication.sendEvent(tiles.viewport(), QEvent(QEvent.Type.Leave))
    assert tiles.is_expanded(0)
    click(tiles,header)
    assert not tiles.is_expanded(0)
    assert not tiles.viewport().grab().isNull()


def test_paged_and_keyboard_selection_all_versions_reachable(qapp, grid):
    g = game_with_versions(23)
    tiles = show_grid(qapp, grid, [g], {"v22":solid("green")})
    item = tiles.item(0)
    tiles.setCurrentItem(item)
    tiles.setFocus()
    QTest.keyClick(tiles, Qt.Key.Key_Space)
    assert tiles.is_expanded(0)
    seen = []
    for page in range(3):
        seen.extend(b.version_id for b in regions(tiles,item) if b.kind=="version")
        if page < 2:
            click(tiles,badge(tiles,item,"page"))
    assert len(seen) == len(set(seen)) == 23
    click(tiles,badge(tiles,item,"version","v22"))
    assert pixel(item) == "#008000" and item.data(_PREFERRED) == "v1"
    QTest.keyClick(tiles, Qt.Key.Key_Right, Qt.KeyboardModifier.ControlModifier)
    assert item.data(_DISPLAYED) == "v1"
    QTest.keyClick(tiles, Qt.Key.Key_Left, Qt.KeyboardModifier.ControlModifier)
    assert item.data(_DISPLAYED) == "v22"
    QTest.keyClick(tiles, Qt.Key.Key_PageDown, Qt.KeyboardModifier.ControlModifier)
    assert item.data(_PAGE) == 0
    QTest.keyClick(tiles, Qt.Key.Key_Space)
    assert not tiles.is_expanded(0)


def test_same_console_editions_distinct_ids_and_labels(qapp, grid):
    g = game_with_versions(2)
    tiles = show_grid(qapp, grid, [g], {"v0":solid("red"),"v1":solid("blue")})
    item = tiles.item(0)
    assert [v[1] for v in item.data(_VERSIONS)] == ["2 Wii — Edition 1","1 Wii — Edition 0"]
    click(tiles,badge(tiles,item,"version","v0"))
    assert pixel(item) == "#ff0000"
    assert item.data(_PREVIEW_LINES)[0] == "Viewing: Wii — Edition 0"
    assert item.data(_PREFERRED) == "v1"
    assert item.data(_LINES)[0] == "Preferred: Wii — Edition 1"


def test_missing_cover_and_reload_reset_exact_preview(qapp, grid):
    tiles = show_grid(qapp,grid,DEMO_GAMES,{"demo-v1":solid("red")})
    item = tiles.item(0)
    click(tiles,badge(tiles,item,"version","demo-v2"))
    assert pixel(item) == placeholder()
    grid.set_front_covers({"demo-v2":solid("blue")})
    assert pixel(item) == "#0000ff" and item.data(_DISPLAYED) == "demo-v2"
    grid.set_library(DEMO_GAMES,front_covers=demo_front_covers())
    item = tiles.item(0)
    assert item.data(_DISPLAYED) == item.data(_PREFERRED) == "demo-v1"
    assert pixel(item) == "#274a79"


def test_preview_rejects_foreign_hidden_and_ambiguous_ids(qapp, grid):
    g = game_with_versions(3)
    g["versions"][2]["id"] = "v0"
    tiles = show_grid(qapp,grid,[g])
    item = tiles.item(0)
    assert [v[0] for v in item.data(_VERSIONS)] == ["v1"]
    assert not tiles.preview_version(item,"v0")
    assert not tiles.preview_version(item,"unknown")
    grid.search.setText("absent")
    assert not tiles.preview_version(item,"v1")
    other = MasterLibraryTiles()
    try:
        other.set_library([g], FrontCoverArt())
        assert not tiles.preview_version(other.item(0),"v1")
    finally:
        other.close()


def test_connected_preview_never_updates_database(qapp,tmp_path):
    path = tmp_path / "library.sqlite3"
    lib = LibraryDatabase(path)
    lib.initialize()
    gid = lib.create_game("Sample Quest","DS")
    first = lib.list_versions(gid)[0]["id"]
    second = lib.add_version(gid,"Wii","Deluxe")
    raw = path.read_bytes()
    panel = ConnectedLibraryPanel(development_path=tmp_path / "unused.sqlite3")
    try:
        assert panel.open_database(path)
        panel.grid.set_front_covers({first:solid("red"),second:solid("blue")})
        panel.grid.view_selector.setCurrentIndex(1)
        tiles = panel.grid.tiles
        item = tiles.item(0)
        assert tiles.preview_version(item,second)
        assert pixel(item) == "#0000ff" and item.data(_PREFERRED) == first
        assert path.read_bytes() == raw
        assert panel.refresh()
        assert tiles.item(0).data(_DISPLAYED) == first
        assert pixel(tiles.item(0)) == placeholder()
        assert path.read_bytes() == raw
    finally:
        panel.close()
