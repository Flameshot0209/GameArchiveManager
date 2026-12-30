"""Persistent graphical artwork review uses synthetic data and explicit store handles."""
from dataclasses import replace

import pytest
from PySide6.QtCore import Qt, QPoint
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QFileDialog, QLabel, QMessageBox

from game_archive_manager.library.artwork_review import PersistentArtworkReviewPanel
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.grid_adapter import LibraryGridAdapter
from game_archive_manager.library.grid_preview import DEMO_GAMES
from game_archive_manager.library.persistent_artwork_cache import PersistentArtworkCache
from game_archive_manager.library.persistent_artwork_demo import (
    DEMO_NAMESPACE, create_demo_store, open_demo_review,
)
from test_artwork_review_gui import images, select, pick, checks, accept
from test_library_front_covers import qapp, color
from test_library_tiles import pixel, placeholder
from test_local_artwork_cache import count, image_bytes


@pytest.fixture
def store(tmp_path):
    return create_demo_store(tmp_path.resolve())


@pytest.fixture
def panel(qapp, store):
    widget = open_demo_review(store)
    yield widget
    widget.close()


def test_native_persistent_assignment_reopens_in_both_views(qapp, panel, store, images, monkeypatch):
    red, blue = images
    originals = [p.read_bytes() for p in images]
    questions = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a: (
        questions.append(a) or QMessageBox.StandardButton.Yes))
    panel.show()
    qapp.processEvents()
    assert "persist" in panel.findChild(QLabel, "artworkSessionNotice").text()
    assert "Keep Saved" in panel.close_button.text()
    assert not panel.assign_button.isEnabled()
    select(panel, "demo-v1")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a: (str(red), ""))
    before = store.path.read_bytes()
    QTest.mouseClick(panel.choose_button, Qt.MouseButton.LeftButton)
    assert panel.review is not None and store.path.read_bytes() == before
    assert "validated safety backup" in panel.details.toPlainText()
    QTest.mouseClick(panel.front, Qt.MouseButton.LeftButton, pos=QPoint(8, panel.front.height()//2))
    QTest.mouseClick(panel.rights, Qt.MouseButton.LeftButton, pos=QPoint(8, panel.rights.height()//2))
    assert panel.assign_button.isEnabled()
    QTest.mouseClick(panel.assign_button, Qt.MouseButton.LeftButton)
    assert questions[-1][-1] == QMessageBox.StandardButton.No
    assert "remain after closing" in questions[-1][2]
    assert "Persistent development assignment recorded" in panel.status.text()
    backup = panel.cache.last_backup_path
    assert backup.is_file()
    select(panel, "demo-v2")
    assert pick(panel, blue, monkeypatch)
    checks(panel)
    assert panel.confirm_assignment()
    assert panel.cache.last_backup_path != backup
    QTest.mouseClick(panel.close_button, Qt.MouseButton.LeftButton)
    assert panel.cache._closed and store.path.is_file() and backup.is_file()
    saved = store.path.read_bytes()
    reopened = open_demo_review(store)
    try:
        reopened.show()
        qapp.processEvents()
        assert "2 version covers loaded" in reopened.status.text()
        select(reopened, "demo-v1")
        assert "Revision 1" in reopened.history.toPlainText()
        parent = reopened.grid.tree.topLevelItem(0)
        item = reopened.grid.tiles.item(0)
        assert color(parent.icon(0)) == pixel(item) == "#ff0000"
        reopened.grid.view_selector.setCurrentIndex(1)
        assert reopened.grid.tiles.preview_version(item, "demo-v2")
        assert pixel(item) == "#0000ff" and color(parent.icon(0)) == "#ff0000"
        assert not reopened.assign_button.isEnabled()
        assert store.path.read_bytes() == saved
    finally:
        reopened.close()
    assert [p.read_bytes() for p in images] == originals


def test_explicit_opt_in_and_exact_handle(qapp, store):
    before = store.path.read_bytes()
    with pytest.raises(PermissionError):
        PersistentArtworkReviewPanel(DEMO_GAMES, store=store, library_namespace=DEMO_NAMESPACE)
    with pytest.raises(ValueError, match="namespace"):
        PersistentArtworkReviewPanel(DEMO_GAMES, store=store, library_namespace="another-library",
                                     development_mode=True)
    with pytest.raises(ValueError, match="identity or format"):
        open_demo_review(replace(store, store_id="0" * 32))
    assert store.path.read_bytes() == before
    assert not list(store.path.parent.glob("pre_assignment.*.sqlite3"))


def test_decline_and_close_during_confirmation_preserve_store(panel, store, images, monkeypatch):
    select(panel, "demo-v1")
    assert pick(panel, images[0], monkeypatch)
    checks(panel)
    before = store.path.read_bytes()
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.No)
    assert not panel.confirm_assignment()
    assert store.path.read_bytes() == before
    def closing(*a):
        panel.close()
        return QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, "question", closing)
    assert not panel.confirm_assignment()
    assert panel.cache._closed and store.path.read_bytes() == before
    reopened = open_demo_review(store)
    try:
        assert count(reopened.cache, "assignments") == 0
        assert pixel(reopened.grid.tiles.item(0)) == placeholder()
    finally:
        reopened.close()


def test_stale_review_across_two_windows(panel, store, images, monkeypatch):
    other = open_demo_review(store)
    try:
        for widget, path in ((panel, images[0]), (other, images[1])):
            select(widget, "demo-v1")
            assert pick(widget, path, monkeypatch)
            checks(widget)
        accept(monkeypatch)
        assert panel.confirm_assignment()
        saved = store.path.read_bytes()
        assert not other.confirm_assignment()
        assert "changed" in other.status.text()
        assert not other.assign_button.isEnabled()
        assert store.path.read_bytes() == saved
        assert other.refresh_covers()
        assert pixel(other.grid.tiles.item(0)) == "#ff0000"
    finally:
        other.close()


def test_saved_revision_distinct_from_refresh_failure(panel, store, images, monkeypatch):
    select(panel, "demo-v1")
    assert pick(panel, images[0], monkeypatch)
    checks(panel)
    accept(monkeypatch)
    def fail(*a):
        raise RuntimeError("Injected display failure")
    monkeypatch.setattr(panel.cache, "load", fail)
    assert panel.confirm_assignment()
    assert "Assignment committed" in panel.status.text()
    assert "Injected display failure" in panel.status.text()
    panel.close()
    reopened = open_demo_review(store)
    try:
        assert pixel(reopened.grid.tiles.item(0)) == "#ff0000"
        assert count(reopened.cache, "assignments") == 1
    finally:
        reopened.close()


def test_development_snapshot_does_not_modify_library(qapp, tmp_path, images, monkeypatch):
    db = tmp_path / "library.sqlite3"
    lib = LibraryDatabase(db)
    lib.initialize()
    gid = lib.create_game("Synthetic Library Quest", "DS")
    vid = lib.list_versions(gid)[0]["id"]
    original = db.read_bytes()
    with PersistentArtworkCache.create(tmp_path.resolve(), "synthetic-db", development_mode=True) as cache:
        handle = cache.store
    def open_panel():
        return PersistentArtworkReviewPanel(
            LibraryGridAdapter(db).load(), store=handle, library_namespace="synthetic-db",
            development_mode=True)
    widget = open_panel()
    try:
        select(widget, vid)
        assert pick(widget, images[0], monkeypatch)
        checks(widget)
        accept(monkeypatch)
        assert widget.confirm_assignment()
    finally:
        widget.close()
    reopened = open_panel()
    try:
        assert pixel(reopened.grid.tiles.item(0)) == "#ff0000"
        assert db.read_bytes() == original
    finally:
        reopened.close()
    assert db.read_bytes() == original
