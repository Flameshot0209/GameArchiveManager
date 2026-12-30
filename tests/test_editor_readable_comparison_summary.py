"""Read-only comparisons remain inspectable as version details grow."""
from __future__ import annotations

from hashlib import sha256

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QPlainTextEdit

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_demo import _demo_database
from game_archive_manager.library.editor_view import TitleEditorPanel
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel


def select_and_compare(panel):
    for index in range(panel.recommendations.topLevelItemCount()):
        item = panel.recommendations.topLevelItem(index)
        entry = item.data(0, Qt.ItemDataRole.UserRole)
        if entry and entry.kind == "similar_title_review":
            panel.recommendations.setCurrentItem(item)
            assert panel._compare_recommendation_games()
            return
    raise AssertionError("No synthetic comparison pair available")


def test_comparison_summary_has_readable_height_and_preserves_detail_panes(tmp_path):
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "source.sqlite3"
    _demo_database(source)
    LibraryDatabase(source).create_game("Sonic Colours", "DS")
    before = sha256(source.read_bytes()).hexdigest()
    panel = TitleEditorPanel(source, tmp_path / "backups", development_mode=False)
    try:
        select_and_compare(panel)
        app.processEvents()
        dialog = panel._compare_games_dialog
        summary = panel._compare_difference_summary
        panes = panel._compare_games_texts
        assert dialog.height() >= 700
        assert summary.height() >= 220
        assert summary.maximumHeight() > 220
        assert summary.isReadOnly()
        assert len(panes) == 2
        assert all(pane.isReadOnly() and pane.height() > 80 for pane in panes)
        report = summary.toPlainText()
        assert "Platform + edition labels only on Game" in report
        assert "sonic_wii" in report
        assert all("Stable game ID:" in pane.toPlainText() for pane in panes)
    finally:
        panel.close()
    assert sha256(source.read_bytes()).hexdigest() == before
    assert not (tmp_path / "backups").exists()


def test_disposable_comparison_long_summary_and_sandbox_cleanup(tmp_path):
    app = QApplication.instance() or QApplication([])
    source = tmp_path / "source.sqlite3"
    _demo_database(source)
    LibraryDatabase(source).create_game("Sonic Colours", "DS")
    before = sha256(source.read_bytes()).hexdigest()
    panel = DisposableTitleEditorPanel(source)
    sandbox = panel.service.database_path.parent
    try:
        select_and_compare(panel)
        app.processEvents()
        summary = panel._compare_difference_summary
        assert summary.height() >= 220
        assert summary.isReadOnly()
        assert "sonic_ds" in summary.toPlainText()
        assert "sonic_wii" in summary.toPlainText()
        assert all(pane.isReadOnly() for pane in panel._compare_games_texts)
    finally:
        panel.close()
    assert not sandbox.exists()
    assert sha256(source.read_bytes()).hexdigest() == before
