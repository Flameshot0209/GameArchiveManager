"""Clipboard reporting is read-only and records the displayed pair snapshot."""
from __future__ import annotations

from hashlib import sha256
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QPushButton
import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_demo import _demo_database
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel
from game_archive_manager.library.editor_view import TitleEditorPanel


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


def _show_pair(panel):
    for index in range(panel.recommendations.topLevelItemCount()):
        item = panel.recommendations.topLevelItem(index)
        entry = item.data(0, Qt.ItemDataRole.UserRole)
        if entry and entry.kind == "similar_title_review" and len(entry.game_ids) == 2:
            panel.recommendations.setCurrentItem(item)
            break
    else:
        raise AssertionError("No current pair recommendation")
    assert panel._compare_recommendation_games() is True
    assert panel._compare_games_dialog.isVisible()


@pytest.mark.parametrize("sandbox", [False, True])
def test_copy_current_pair_snapshot_without_source_write(qapp, tmp_path, sandbox):
    source = tmp_path / "source.sqlite3"
    _demo_database(source)
    other = LibraryDatabase(source).create_game("Sonic Colours", "DS")
    before = sha256(source.read_bytes()).hexdigest()
    backups = tmp_path / "readonly_backups"
    panel = (DisposableTitleEditorPanel(source) if sandbox else
             TitleEditorPanel(source, backups, development_mode=False))
    sandbox_root = panel.service.database_path.parent if sandbox else None
    old_clipboard = qapp.clipboard().text()
    try:
        assert panel._copy_comparison_report() is False
        _show_pair(panel)
        buttons = panel._compare_games_dialog.findChildren(QPushButton)
        copy = [button for button in buttons
                if button.objectName() == "copyComparisonReport"]
        assert len(copy) == 1
        copy[0].click()
        report = qapp.clipboard().text()
        assert "READ-ONLY COMPARISON SNAPSHOT" in report
        assert "Platform + edition labels present on both IDs: 1" in report
        assert "demo_sonic" in report
        assert other in report
        assert "sonic_ds" in report
        assert "sonic_wii" in report
        assert "Do not merge, transfer or remove" in report
        assert panel._compare_difference_summary.toPlainText() in report
        panel._compare_games_dialog.close()
        assert panel._copy_comparison_report() is False
        assert qapp.clipboard().text() == report
        assert sha256(source.read_bytes()).hexdigest() == before
        assert not backups.exists()
    finally:
        panel.close()
        qapp.clipboard().setText(old_clipboard)
    if sandbox:
        assert not sandbox_root.exists()
    assert sha256(source.read_bytes()).hexdigest() == before


def test_copy_does_not_query_or_mutate_after_comparison(qapp, tmp_path, monkeypatch):
    source = tmp_path / "source.sqlite3"
    _demo_database(source)
    LibraryDatabase(source).create_game("Sonic Colours", "DS")
    panel = TitleEditorPanel(source, tmp_path / "backups", development_mode=False)
    old_clipboard = qapp.clipboard().text()
    try:
        _show_pair(panel)
        expected = panel._compare_difference_summary.toPlainText()
        def forbidden(*args, **kwargs):
            raise AssertionError("Copy attempted to rescan or write a database")
        monkeypatch.setattr(panel.service, "recommendation_context", forbidden)
        panel._compare_games_dialog.findChild(
            QPushButton, "copyComparisonReport"
        ).click()
        assert expected in qapp.clipboard().text()
    finally:
        panel.close()
        qapp.clipboard().setText(old_clipboard)
