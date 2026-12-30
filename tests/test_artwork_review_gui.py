"""Disposable artwork review UI, exact selection, file isolation and lifecycle."""
from copy import deepcopy
from contextlib import closing
import sqlite3

import pytest
from PySide6.QtCore import Qt, QPoint
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QMessageBox

from game_archive_manager.library.artwork_review import (
    DisposableArtworkReviewPanel, read_selected_cover,
)
from game_archive_manager.library.connected_view import ConnectedLibraryPanel
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.grid_preview import DEMO_GAMES
from game_archive_manager.library.tile_view import _PREFERRED, _DISPLAYED
from test_library_front_covers import qapp, color
from test_library_tiles import pixel, placeholder
from test_local_artwork_cache import image_bytes, assign, review, count


@pytest.fixture
def panel(qapp):
    widget = DisposableArtworkReviewPanel(DEMO_GAMES)
    yield widget
    widget.close()


@pytest.fixture
def images(tmp_path):
    paths = []
    for name in ("red", "blue"):
        path = tmp_path / (name + ".png")
        path.write_bytes(image_bytes(name))
        paths.append(path)
    return tuple(paths)


def select(panel, vid):
    index = panel.version.findData(vid)
    assert index >= 0
    panel.version.setCurrentIndex(index)


def pick(panel, path, monkeypatch):
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a: (str(path), ""))
    return panel.choose_image()


def checks(panel):
    panel.front.setChecked(True)
    panel.rights.setChecked(True)


def accept(monkeypatch):
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)


def test_native_review_assign_replace_and_shared_views(qapp, panel, images, monkeypatch):
    red, blue = images
    source = [p.read_bytes() for p in images]
    questions = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a: (
        questions.append(a) or QMessageBox.StandardButton.Yes))
    panel.show()
    qapp.processEvents()
    assert not panel.choose_button.isEnabled() and not panel.assign_button.isEnabled()
    select(panel, "demo-v1")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a: (str(red), ""))
    raw = panel.cache._path.read_bytes()
    QTest.mouseClick(panel.choose_button, Qt.MouseButton.LeftButton)
    assert panel.review is not None and panel.details.isReadOnly()
    assert "Version ID: demo-v1" in panel.details.toPlainText()
    assert panel.image.pixmap().toImage().pixelColor(0, 0).name() == "#ff0000"
    assert panel.cache._path.read_bytes() == raw
    assert not panel.assign_button.isEnabled()
    QTest.mouseClick(panel.front, Qt.MouseButton.LeftButton, pos=QPoint(8, panel.front.height()//2))
    assert not panel.assign_button.isEnabled()
    QTest.mouseClick(panel.rights, Qt.MouseButton.LeftButton, pos=QPoint(8, panel.rights.height()//2))
    assert panel.assign_button.isEnabled()
    QTest.mouseClick(panel.assign_button, Qt.MouseButton.LeftButton)
    assert panel.review is None and not panel.assign_button.isEnabled()
    assert questions[-1][-1] == QMessageBox.StandardButton.No
    assert "Revision 1" in panel.history.toPlainText()
    item = panel.grid.tiles.item(0)
    parent = panel.grid.tree.topLevelItem(0)
    assert pixel(item) == color(parent.icon(0)) == "#ff0000"
    assert "Temporary assignment recorded" in panel.status.text()
    select(panel, "demo-v2")
    assert pick(panel, blue, monkeypatch)
    checks(panel)
    assert panel.confirm_assignment()
    panel.grid.view_selector.setCurrentIndex(1)
    assert panel.grid.tiles.preview_version(item, "demo-v2")
    assert pixel(item) == "#0000ff" and item.data(_PREFERRED) == "demo-v1"
    assert item.data(_DISPLAYED) == "demo-v2"
    assert color(parent.icon(0)) == "#ff0000"
    select(panel, "demo-v1")
    assert pick(panel, blue, monkeypatch)
    checks(panel)
    assert panel.confirm_assignment()
    assert "Revision 1" in panel.history.toPlainText() and "Revision 2" in panel.history.toPlainText()
    assert count(panel.cache, "images") == 2 and count(panel.cache, "assignments") == 3
    assert color(parent.icon(0)) == "#0000ff"
    assert panel.refresh_covers()
    assert [p.read_bytes() for p in images] == source


def test_cancel_and_selection_change_in_confirmation(panel, images, monkeypatch):
    select(panel, "demo-v1")
    assert pick(panel, images[0], monkeypatch)
    checks(panel)
    raw = panel.cache._path.read_bytes()
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.No)
    assert not panel.confirm_assignment()
    assert panel.cache._path.read_bytes() == raw
    def changed(*a):
        select(panel, "demo-v2")
        return QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, "question", changed)
    assert not panel.confirm_assignment()
    assert panel.review is None and not panel.front.isChecked() and not panel.rights.isChecked()
    assert panel.cache._path.read_bytes() == raw


def test_cancel_picker_invalidates_previous_review(panel,images,monkeypatch):
    select(panel,"demo-v1")
    assert pick(panel,images[0],monkeypatch)
    checks(panel)
    monkeypatch.setattr(QFileDialog,"getOpenFileName",lambda *a: ("",""))
    assert not panel.choose_image()
    assert panel.review is None and not panel.assign_button.isEnabled()
    assert count(panel.cache,"assignments") == 0


def test_selection_change_in_file_picker(panel,images,monkeypatch):
    select(panel,"demo-v1")
    def changed(*a):
        select(panel,"demo-v2")
        return str(images[0]),""
    monkeypatch.setattr(QFileDialog,"getOpenFileName",changed)
    assert not panel.choose_image()
    assert panel.review is None and count(panel.cache,"assignments") == 0


def test_stale_assignment_refused(panel,images,monkeypatch):
    select(panel,"demo-v1")
    assert pick(panel,images[0],monkeypatch)
    checks(panel)
    assign(panel.cache,review(panel.cache,raw=image_bytes("green")))
    accept(monkeypatch)
    raw = panel.cache._path.read_bytes()
    assert not panel.confirm_assignment()
    assert "changed" in panel.status.text()
    assert not panel.assign_button.isEnabled()
    assert panel.cache._path.read_bytes() == raw
    assert panel.refresh_covers()
    assert pixel(panel.grid.tiles.item(0)) == "#008000"


@pytest.mark.parametrize("kind",["wrong_extension","missing","invalid","empty","oversize","relative"])
def test_invalid_selection_refused(panel,tmp_path,monkeypatch,kind):
    import game_archive_manager.library.artwork_review as module
    path = tmp_path / "cover.png"
    if kind == "wrong_extension":
        path = path.with_suffix(".txt")
        path.write_bytes(image_bytes())
    elif kind == "invalid":
        path.write_bytes(b"not a picture")
    elif kind == "empty":
        path.write_bytes(b"")
    elif kind == "oversize":
        path.write_bytes(image_bytes())
        monkeypatch.setattr(module,"_MAX_BYTES",1)
    elif kind == "relative":
        path = path.relative_to(tmp_path)
    select(panel,"demo-v1")
    raw = panel.cache._path.read_bytes()
    assert not pick(panel,path,monkeypatch)
    assert "Review unavailable" in panel.status.text()
    assert panel.review is None and not panel.assign_button.isEnabled()
    assert panel.cache._path.read_bytes() == raw


def test_selected_source_bytes_frozen_at_review(panel,images,monkeypatch):
    select(panel,"demo-v1")
    assert pick(panel,images[0],monkeypatch)
    # Confirmation uses the image actually displayed, never silently rereads a path.
    images[0].write_bytes(image_bytes("green"))
    checks(panel)
    accept(monkeypatch)
    assert panel.confirm_assignment()
    assert pixel(panel.grid.tiles.item(0)) == "#ff0000"
    assert images[0].read_bytes() == image_bytes("green")


def test_damaged_cache_reports_warning_and_placeholder(panel,images,monkeypatch):
    select(panel,"demo-v1")
    assert pick(panel,images[0],monkeypatch)
    checks(panel)
    accept(monkeypatch)
    assert panel.confirm_assignment()
    with closing(sqlite3.connect(panel.cache._path)) as db,db:
        db.execute("UPDATE images SET png=?",(b"damaged",))
    assert panel.refresh_covers()
    assert "damaged" in panel.status.text()
    assert pixel(panel.grid.tiles.item(0)) == placeholder()


def test_committed_assignment_distinct_from_display_failure(panel,images,monkeypatch):
    select(panel,"demo-v1")
    assert pick(panel,images[0],monkeypatch)
    checks(panel)
    accept(monkeypatch)
    def fail(*a):
        raise RuntimeError("Injected display failure")
    monkeypatch.setattr(panel.cache,"load",fail)
    assert panel.confirm_assignment()
    assert "Assignment committed" in panel.status.text()
    assert "Injected display failure" in panel.status.text()
    assert count(panel.cache,"assignments") == 1


def test_close_during_confirmation_discards_cache(panel,images,monkeypatch):
    select(panel,"demo-v1")
    assert pick(panel,images[0],monkeypatch)
    checks(panel)
    root = panel.cache._path.parent
    def close(*a):
        panel.close()
        return QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox,"question",close)
    assert not panel.confirm_assignment()
    assert not root.exists()
    assert not panel.choose_image() and not panel.refresh_covers()


def test_connected_session_opt_in_reload_and_close(qapp,tmp_path,images,monkeypatch):
    source = tmp_path / "library.sqlite3"
    lib = LibraryDatabase(source)
    lib.initialize()
    gid = lib.create_game("Sample Quest","DS")
    vid = lib.list_versions(gid)[0]["id"]
    raw = source.read_bytes()
    connected = ConnectedLibraryPanel(development_path=tmp_path/"unused.sqlite3")
    try:
        assert not connected.artwork_button.isEnabled()
        assert not connected.open_artwork_review()
        assert connected.open_database(source)
        assert connected.artwork_button.isEnabled()
        monkeypatch.setattr(QMessageBox,"question",lambda *a: QMessageBox.StandardButton.No)
        assert not connected.open_artwork_review()
        assert connected._artwork_review_window is None
        accept(monkeypatch)
        assert connected.open_artwork_review()
        window = connected._artwork_review_window
        assert connected.open_artwork_review() and connected._artwork_review_window is window
        root = window.cache._path.parent
        select(window,vid)
        assert pick(window,images[0],monkeypatch)
        checks(window)
        assert window.confirm_assignment()
        assert pixel(window.grid.tiles.item(0)) == "#ff0000"
        assert pixel(connected.grid.tiles.item(0)) == placeholder()
        assert source.read_bytes() == raw
        assert connected.refresh()
        assert connected._artwork_review_window is None and not root.exists()
        assert connected.open_artwork_review()
        root = connected._artwork_review_window.cache._path.parent
    finally:
        connected.close()
    assert not root.exists()
    assert source.read_bytes() == raw
