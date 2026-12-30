"""Acceptance checks of the actual default generated owner workspace."""
import pytest
from PySide6.QtWidgets import QApplication, QMessageBox, QInputDialog
from game_archive_manager.app import MainWindow
from game_archive_manager.core.runtime_root import RuntimeConfig, RuntimeRoot
from game_archive_manager.core.runtime_run import RuntimeFixtureRun
from game_archive_manager.library.grid_adapter import LibraryGridAdapter
from test_import_mapping import csv_source

@pytest.mark.parametrize("mode", ["standard", "portable"])
def test_live_owner_title_import_export_tabs_and_restart(tmp_path, monkeypatch, mode):
    app = QApplication.instance() or QApplication([])
    dev = dict(development_mode=True, confirmed=True)
    runtime = RuntimeRoot.create(tmp_path / "runtime", RuntimeConfig(mode, "conservative"), **dev)
    run = RuntimeFixtureRun.create(runtime, **dev)
    window = MainWindow(generated_library_runtime_run=run)
    panel = window.generated_library_view.connected_panel
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QInputDialog, "getItem", lambda *a, **k: ("CSV (.csv)", True))
    def fail_warning(*args, **kwargs):
        raise AssertionError(str(args[1:]))
    monkeypatch.setattr(QMessageBox, "warning", fail_warning)
    window.resize(1600, 850)
    window.show()
    try:
        assert panel.live_workspace
        if panel.library_path is None:
            assert panel.create_development_library(), panel.connection_status.text()
        source = panel.library_path
        original = source.read_bytes()
        original_game = next(g for g in LibraryGridAdapter(source).load() if g["title"] == "Generated Adventure")
        # Confirm covers persist, are visible in the master grid, and remain
        # tied to exact version identity through subsequent edits/import.
        from PySide6.QtGui import QImage, QColor
        from PySide6.QtWidgets import QFileDialog
        racing = next(g for g in LibraryGridAdapter(source).load() if g["title"] == "Generated Racing")
        vid = racing["versions"][0]["id"]
        image_path = tmp_path / "test-cover.png"
        image = QImage(32, 48, QImage.Format.Format_RGB32)
        image.fill(QColor("#235c8c"))
        assert image.save(str(image_path))
        monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(image_path), "PNG"))
        assert panel.open_artwork_review(), panel.connection_status.text()
        artwork = panel._artwork_review_window
        artwork.version_search.setText("Generated Racing")
        assert artwork.version.currentData() == vid
        assert artwork.choose_image(), artwork.status.text()
        artwork.front.setChecked(True)
        artwork.rights.setChecked(True)
        assert artwork.confirm_assignment(), artwork.status.text()
        assert panel.grid._front_covers.has_cover(vid)
        panel.workspace_tabs.close_index(panel.workspace_tabs.currentIndex())
        assert panel._artwork_review_window is None
        assert panel.grid._front_covers.has_cover(vid)
        assert panel.open_artwork_review()
        assert panel._artwork_review_window.grid._front_covers.has_cover(vid)
        assert panel.open_spreadsheet_import()
        preview = panel._import_dialog
        spreadsheet = csv_source(tmp_path, rows=[["No", "Live Pending Quest", "PS3", "", "", ""]])
        original_sheet = spreadsheet.read_bytes()
        preview.review.load_file(spreadsheet)
        assert panel.open_title_edit_sandbox()
        editor = panel._sandbox_editor
        app.processEvents()
        assert editor.sandbox_actions_menu.width() < 220
        assert editor.rename_button.width() < 220
        editor.new_name.setText("Owner live rename")
        editor.rename_button.click()
        assert panel.library_path != source, panel.connection_status.text()
        assert panel._sandbox_editor is editor
        assert any(g["id"] == original_game["id"] and g["title"] == "Owner live rename" for g in LibraryGridAdapter(panel.library_path).load())
        assert any(panel.grid.tree.topLevelItem(i).text(0) == "Owner live rename"
                   for i in range(panel.grid.tree.topLevelItemCount()))
        assert source.read_bytes() == original
        assert panel.grid._front_covers.has_cover(vid)
        assert panel._artwork_review_window is not None
        assert panel.open_generated_export(), panel.connection_status.text()
        assert not preview.open_execution()
        assert "changed" in preview.review.safety.text()
        assert panel.open_spreadsheet_import()
        panel.workspace_tabs.close_index(panel.workspace_tabs.currentIndex())
        assert panel._import_dialog is None
        app.processEvents()
        assert panel.open_spreadsheet_import()
        preview = panel._import_dialog
        preview.review.load_file(spreadsheet)
        row = preview.review.session.plan.rows[0]
        preview.review.session.approve_new(row.source_row)
        assert panel.open_generated_export()
        assert preview.open_execution()
        execution = preview._execution_dialog
        monkeypatch.setattr(execution.review, "_confirm_permanent_import", lambda *a: True)
        assert execution.review.execute_import()
        assert panel._import_dialog is None
        assert panel._sandbox_editor is not None
        games = LibraryGridAdapter(panel.library_path).load()
        assert {g["title"] for g in games} >= {"Owner live rename", "Live Pending Quest"}
        pending = panel.pending_panel
        pending.console.setCurrentText("PS3")
        assert pending.games.item(0).text() == "Live Pending Quest"
        assert source.read_bytes() == original
        assert spreadsheet.read_bytes() == original_sheet
        saved = panel.library_path
        assert window.close()
        app.processEvents()
        fresh = MainWindow(generated_library_runtime_run=RuntimeFixtureRun.create(runtime, **dev))
        try:
            assert fresh.generated_library_view.connected_panel.library_path == saved
            assert fresh.generated_library_view.connected_panel.grid._front_covers.has_cover(vid)
        finally:
            fresh.close()
    finally:
        window.close()

def test_artwork_search_filters_exact_versions_at_scale(tmp_path):
    from game_archive_manager.library.artwork_review import DisposableArtworkReviewPanel
    from game_archive_manager.library.database import LibraryDatabase
    from game_archive_manager.library.digital import DigitalArchive
    from game_archive_manager.library.physical import PhysicalCollection
    app = QApplication.instance() or QApplication([])
    path = tmp_path / "library.sqlite3"
    db = LibraryDatabase(path)
    db.initialize()
    PhysicalCollection(path).initialize()
    DigitalArchive(path).initialize()
    db.create_game("Owner search target", "PS2")
    example = LibraryGridAdapter(path).load()[0]
    from copy import deepcopy
    games = []
    for i in range(1201):
        g = deepcopy(example)
        g["id"] = f"game-{i}"
        g["title"] = f"Test Game {i:04d}"
        v = g["versions"][0]
        v["id"] = f"version-{i}"
        v["platform"] = "PS2" if i % 2 else "Wii"
        games.append(g)
    panel = DisposableArtworkReviewPanel(games)
    try:
        panel.version_search.setText("Test Game 1200")
        assert panel.version.count() == 2
        assert panel.version.currentData() == "version-1200"
        panel.console_filter.setCurrentText("PS2")
        assert panel.version.count() == 1
        assert not panel.choose_button.isEnabled()
        panel.console_filter.setCurrentText("Wii")
        assert panel.version.currentData() == "version-1200"
    finally:
        panel.close()
