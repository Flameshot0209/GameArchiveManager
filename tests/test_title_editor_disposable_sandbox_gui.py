"""End-to-end checks for the temporary title-editing sandbox.

All source libraries are synthetic and disposable; no production game library,
ROM, archive, original spreadsheet or external-media path is accessed.
"""
from __future__ import annotations

from pathlib import Path
import sqlite3

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from game_archive_manager.library.connected_view import ConnectedLibraryPanel
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_view import TitleEditorPanel


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def _library(path: Path, title="Sample Adventure"):
    core = LibraryDatabase(path)
    core.initialize()
    game_id = core.create_game(title, "PS2")
    return path, game_id


def _open_review(path, qapp, tmp_path):
    panel = ConnectedLibraryPanel(development_path=tmp_path / "other_development.sqlite3")
    assert panel.open_database(path)
    assert panel.open_title_review()
    assert panel._title_review_window.sandbox_button is not None
    assert not panel._title_review_window.rename_button.isEnabled()
    assert not panel._title_review_window.alias_button.isEnabled()
    return panel


def test_sandbox_needs_explicit_confirmation_and_stays_separate(qapp, tmp_path, monkeypatch):
    source, _ = _library(tmp_path / "source.sqlite3")
    before = source.read_bytes()
    panel = _open_review(source, qapp, tmp_path)
    try:
        monkeypatch.setattr(
            QMessageBox, "question",
            lambda *a, **kw: QMessageBox.StandardButton.No,
        )
        panel._title_review_window.sandbox_button.click()
        assert panel._sandbox_editor is None
        assert source.read_bytes() == before
        assert panel._title_review_window.service.database_path == source.resolve()
        assert not (tmp_path / "other_development.sqlite3").exists()
    finally:
        panel.close()


def test_accepted_sandbox_is_an_independent_disposable_copy(qapp, tmp_path, monkeypatch):
    source, gid = _library(tmp_path / "source.sqlite3")
    before = source.read_bytes()
    panel = _open_review(source, qapp, tmp_path)
    try:
        monkeypatch.setattr(
            QMessageBox, "question",
            lambda *a, **kw: QMessageBox.StandardButton.Yes,
        )
        panel._title_review_window.sandbox_button.click()
        sandbox = panel._sandbox_editor
        assert isinstance(sandbox, TitleEditorPanel)
        assert sandbox is not panel._title_review_window
        assert sandbox.development_mode is True
        assert sandbox.service.development_mode is True
        assert sandbox._sandbox_source == source.resolve()
        assert sandbox.service.database_path != source.resolve()
        assert sandbox.service.database_path.is_file()
        assert sandbox.service.games()[0][0] == gid
        assert "DISPOSABLE SANDBOX" in sandbox.destination.text()
        assert str(source.resolve()) in sandbox.destination.text()
        assert sandbox.sandbox_button is None
        assert not panel._title_review_window.rename_button.isEnabled()
        assert source.read_bytes() == before
        assert not sandbox.service.backup_path.exists()
        assert not (tmp_path / "other_development.sqlite3").exists()
    finally:
        panel.close()


def test_sandbox_rename_writes_only_to_copy_then_removes_everything(
    qapp, tmp_path, monkeypatch
):
    source, original_id = _library(tmp_path / "source.sqlite3")
    before = source.read_bytes()
    panel = _open_review(source, qapp, tmp_path)
    try:
        monkeypatch.setattr(
            QMessageBox, "question",
            lambda *a, **kw: QMessageBox.StandardButton.Yes,
        )
        assert panel.open_title_edit_sandbox()
        sandbox = panel._sandbox_editor
        temporary_root = sandbox.service.database_path.parent
        assert temporary_root.is_dir()
        assert sandbox._game_id() == original_id
        sandbox.new_name.setText("Temporary Rename")
        sandbox._rename()
        assert any(
            gid == original_id and title == "Temporary Rename"
            for gid, title, _ in sandbox.service.games()
        )
        assert sandbox.service.backup_path.is_file()
        assert source.read_bytes() == before
        assert LibraryDatabase(source).list_games()[0]["title"] == "Sample Adventure"
        assert panel._title_review_window.service.games()[0][1] == "Sample Adventure"
        with sqlite3.connect(source) as db:
            assert db.execute(
                "SELECT 1 FROM sqlite_master WHERE name='gam_editor_meta'"
            ).fetchone() is None
        sandbox.close()
        assert panel._sandbox_editor is None
        assert not temporary_root.exists()
        assert source.read_bytes() == before
    finally:
        panel.close()


def test_same_source_reuses_sandbox_without_new_confirmation(qapp, tmp_path, monkeypatch):
    source, _ = _library(tmp_path / "source.sqlite3")
    panel = _open_review(source, qapp, tmp_path)
    questions = []
    def ask(*args, **kwargs):
        questions.append((args, kwargs))
        return QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, "question", ask)
    try:
        assert panel.open_title_edit_sandbox()
        first = panel._sandbox_editor
        assert panel.open_title_edit_sandbox()
        assert panel._sandbox_editor is first
        assert len(questions) == 1
    finally:
        panel.close()


def test_switching_source_closes_sandbox_and_cleans_up(qapp, tmp_path, monkeypatch):
    first, _ = _library(tmp_path / "one.sqlite3")
    second, _ = _library(tmp_path / "two.sqlite3", "Other Game")
    before_first, before_second = first.read_bytes(), second.read_bytes()
    panel = _open_review(first, qapp, tmp_path)
    try:
        monkeypatch.setattr(
            QMessageBox, "question",
            lambda *a, **kw: QMessageBox.StandardButton.Yes,
        )
        assert panel.open_title_edit_sandbox()
        sandbox = panel._sandbox_editor
        root = sandbox.service.database_path.parent
        assert panel.open_database(second)
        assert panel._sandbox_editor is None
        assert not root.exists()
        assert panel.library_path == second
        assert first.read_bytes() == before_first
        assert second.read_bytes() == before_second
    finally:
        panel.close()


def test_corrupted_source_after_open_refuses_sandbox(qapp, tmp_path, monkeypatch):
    source, _ = _library(tmp_path / "source.sqlite3")
    panel = _open_review(source, qapp, tmp_path)
    try:
        monkeypatch.setattr(
            QMessageBox, "question",
            lambda *a, **kw: QMessageBox.StandardButton.Yes,
        )
        source.write_bytes(b"no longer a sqlite database")
        assert not panel.open_title_edit_sandbox()
        assert panel._sandbox_editor is None
        assert "Could not open disposable Title Editor" in panel.connection_status.text()
    finally:
        panel.close()


def test_direct_read_only_panel_does_not_offer_sandbox_without_host(qapp, tmp_path):
    source, _ = _library(tmp_path / "source.sqlite3")
    panel = TitleEditorPanel(source, tmp_path / "backups", development_mode=False)
    try:
        assert panel.sandbox_button is None
        assert not panel.rename_button.isEnabled()
        assert not panel.alias_button.isEnabled()
    finally:
        panel.close()
