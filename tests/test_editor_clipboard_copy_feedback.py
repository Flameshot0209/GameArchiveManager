"""A Windows clipboard lock must not be reported as a successful copy."""
from __future__ import annotations

from hashlib import sha256

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QLabel
import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_demo import _demo_database
from game_archive_manager.library.editor_view import TitleEditorPanel


@pytest.fixture
def app():
    return QApplication.instance() or QApplication([])


def _comparison(panel):
    for index in range(panel.recommendations.topLevelItemCount()):
        item = panel.recommendations.topLevelItem(index)
        entry = item.data(0, Qt.ItemDataRole.UserRole)
        if entry and entry.kind == "similar_title_review":
            panel.recommendations.setCurrentItem(item)
            assert panel._compare_recommendation_games()
            return
    raise AssertionError("No synthetic recommendation pair found")


def test_success_reports_verified_copy_and_resets_on_reopen(app, tmp_path):
    path = tmp_path / "original.sqlite3"
    _demo_database(path)
    LibraryDatabase(path).create_game("Sonic Colours", "DS")
    before = sha256(path.read_bytes()).hexdigest()
    panel = TitleEditorPanel(path, tmp_path / "backups", development_mode=False)
    clipboard_before = app.clipboard().text()
    try:
        _comparison(panel)
        status = panel._compare_games_dialog.findChild(
            QLabel, "comparisonCopyStatus"
        )
        assert status is not None
        assert status.text() == ""
        assert panel._copy_comparison_report() is True
        assert status.text() == "Comparison report copied to clipboard."
        assert "demo_sonic" in app.clipboard().text()
        panel._compare_games_dialog.close()
        _comparison(panel)
        assert status.text() == ""
    finally:
        panel.close()
        app.clipboard().setText(clipboard_before)
    assert sha256(path.read_bytes()).hexdigest() == before
    assert not (tmp_path / "backups").exists()


def test_unverified_copy_reports_failure_without_writing_source(
    app, tmp_path, monkeypatch
):
    path = tmp_path / "original.sqlite3"
    _demo_database(path)
    LibraryDatabase(path).create_game("Sonic Colours", "DS")
    before = sha256(path.read_bytes()).hexdigest()
    panel = TitleEditorPanel(path, tmp_path / "backups", development_mode=False)
    clipboard_before = app.clipboard().text()
    try:
        _comparison(panel)
        monkeypatch.setattr(panel, "_write_verified_clipboard", lambda _text: False)
        assert panel._copy_comparison_report() is False
        assert "could not be verified" in panel._compare_copy_status.text()
        assert "try again" in panel._compare_copy_status.text()
        assert app.clipboard().text() == clipboard_before
    finally:
        panel.close()
    assert sha256(path.read_bytes()).hexdigest() == before
    assert not (tmp_path / "backups").exists()


def test_clipboard_backend_exception_is_not_success():
    class LockedClipboard:
        def setText(self, _text):
            raise RuntimeError("Windows clipboard busy")

    assert TitleEditorPanel._write_verified_clipboard(
        "report", clipboard=LockedClipboard()
    ) is False


def test_clipboard_backend_mismatched_readback_is_not_success():
    class ContendedClipboard:
        def setText(self, _text):
            pass

        def text(self):
            return "stale text from another clipboard owner"

    assert TitleEditorPanel._write_verified_clipboard(
        "report", clipboard=ContendedClipboard()
    ) is False
