"""Read-only title review is reachable from the main connected-library window."""
from __future__ import annotations

import os
import sqlite3
from hashlib import sha256

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication

from game_archive_manager.library.connected_view import ConnectedLibraryPanel
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_view import TitleEditorPanel


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def build_library(path, title="Example Adventure"):
    db = LibraryDatabase(path)
    db.initialize()
    db.create_game(title, "PS2")
    return path


def test_entry_disabled_without_connected_library(app, tmp_path):
    missing = tmp_path / "absent" / "development.sqlite3"
    panel = ConnectedLibraryPanel(development_path=missing)
    try:
        assert not panel.title_review_button.isEnabled()
        assert not panel.open_title_review()
        assert panel._title_review_window is None
        assert not missing.exists()
        assert not missing.parent.exists()
    finally:
        panel.close()


def test_development_filename_does_not_enable_editor_writes(app, tmp_path):
    path = build_library(tmp_path / "development.sqlite3")
    before = sha256(path.read_bytes()).hexdigest()
    panel = ConnectedLibraryPanel(development_path=path)
    try:
        assert panel.title_review_button.isEnabled()
        assert panel.open_title_review()
        viewer = panel._title_review_window
        assert isinstance(viewer, TitleEditorPanel)
        assert viewer.development_mode is False
        assert viewer.service.development_mode is False
        assert "READ ONLY" in viewer.destination.text()
        assert str(path.resolve()) in viewer.destination.text()
        assert not viewer.rename_button.isEnabled()
        assert not viewer.alias_button.isEnabled()
        assert not viewer.keep_separate_button.isEnabled()
        assert not viewer.review_later_button.isEnabled()
        assert viewer.tree.topLevelItemCount() == 1
        assert sha256(path.read_bytes()).hexdigest() == before
        assert not (tmp_path / "title_review_backups").exists()
        with sqlite3.connect(path) as db:
            assert not db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='gam_editor_meta'"
            ).fetchone()
    finally:
        panel.close()


def test_external_database_uses_read_only_title_review(app, tmp_path):
    external = build_library(tmp_path / "external.sqlite3", "External Title")
    before = external.read_bytes()
    panel = ConnectedLibraryPanel(development_path=tmp_path / "unused.sqlite3")
    try:
        assert panel.open_database(external)
        assert not panel.import_button.isEnabled()
        assert panel.title_review_button.isEnabled()
        panel.title_review_button.click()
        viewer = panel._title_review_window
        assert viewer is not None
        assert viewer.development_mode is False
        assert viewer.service.development_mode is False
        assert viewer.service.database_path == external.resolve()
        assert viewer.tree.topLevelItem(0).text(0).startswith("External Title")
        assert external.read_bytes() == before
        assert not (tmp_path / "title_review_backups").exists()
        assert not (tmp_path / "unused.sqlite3").exists()
    finally:
        panel.close()


def test_reuse_same_window_then_close_it_when_library_changes(app, tmp_path):
    one = build_library(tmp_path / "one.sqlite3", "First Game")
    two = build_library(tmp_path / "two.sqlite3", "Second Game")
    panel = ConnectedLibraryPanel(development_path=tmp_path / "not_created.sqlite3")
    try:
        assert panel.open_database(one)
        assert panel.open_title_review()
        first = panel._title_review_window
        assert panel.open_title_review()
        assert panel._title_review_window is first
        assert panel.refresh()
        assert panel._title_review_window is first
        assert panel.open_database(two)
        assert not first.isVisible()
        assert panel._title_review_window is None
        assert panel.open_title_review()
        second = panel._title_review_window
        assert second is not first
        assert second.service.database_path == two.resolve()
        assert second.development_mode is False
    finally:
        panel.close()
    assert panel._title_review_window is None


def test_failed_switch_preserves_existing_read_only_window(app, tmp_path):
    good = build_library(tmp_path / "good.sqlite3")
    bad = tmp_path / "bad.sqlite3"
    bad.write_bytes(b"not sqlite")
    before = bad.read_bytes()
    panel = ConnectedLibraryPanel(development_path=tmp_path / "unused.sqlite3")
    try:
        assert panel.open_database(good)
        assert panel.open_title_review()
        previous = panel._title_review_window
        assert not panel.open_database(bad)
        assert panel.library_path == good
        assert panel._title_review_window is previous
        assert previous.isVisible()
        assert bad.read_bytes() == before
        assert not panel.import_button.isEnabled()
    finally:
        panel.close()
