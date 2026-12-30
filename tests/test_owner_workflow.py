"""Owner acceptance regressions: compact navigation and automatic generated work."""
import os
import subprocess
import sys
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from game_archive_manager.library.connected_view import ConnectedLibraryPanel
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection


def test_library_compact_tabs_keep_search_and_source(tmp_path):
    app = QApplication.instance() or QApplication([])
    path = tmp_path / "generated.sqlite3"
    db = LibraryDatabase(path)
    db.initialize()
    PhysicalCollection(path).initialize()
    DigitalArchive(path).initialize()
    db.create_game("Owner test title", "PS2")
    original = path.read_bytes()
    panel = ConnectedLibraryPanel(development_path=path, compact_workspace=True)
    try:
        panel.resize(480, 360)
        panel.show()
        app.processEvents()
        assert panel.title_review_button.isHidden()
        panel.library_menu.populate()
        action = next(a for a in panel.library_menu._menu.actions() if a.text() == panel.title_review_button.text())
        assert action.isEnabled()
        panel.grid.search.setText("Owner test")
        action.trigger()
        app.processEvents()
        tabs = panel.workspace_tabs
        editor = panel._title_review_window
        assert tabs.count() == 2 and editor.isVisible()
        editor.title_search.setText("Owner")
        tabs.setCurrentWidget(tabs.primary)
        assert panel.grid.search.text() == "Owner test"
        panel.open_title_review()
        assert tabs.count() == 2 and editor.title_search.text() == "Owner"
        tabs.close_index(tabs.currentIndex())
        assert tabs.count() == 1
        assert path.read_bytes() == original
    finally:
        panel.close()


@pytest.mark.parametrize("stop_early", [False, True])
def test_generated_batch_native_hidden_tab(stop_early):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", QTWEBENGINE_CHROMIUM_FLAGS="--disable-gpu")
    result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), str(stop_early)],
                            env=env, capture_output=True, text=True, timeout=160)
    assert result.returncode == 0, result.stdout + "\n" + result.stderr
    assert "BATCH PASS" in result.stdout


def _batch_case(stop_early):
    from tempfile import TemporaryDirectory
    from time import monotonic
    from PySide6.QtCore import QEventLoop, QTimer
    from game_archive_manager.app import MainWindow
    from game_archive_manager.core.runtime_root import RuntimeConfig, RuntimeRoot
    from game_archive_manager.core.runtime_run import RuntimeFixtureRun
    from game_archive_manager.core.runtime_workload_gate import RuntimeWorkloadGate
    from game_archive_manager.library.generated_batch_runner import eligible_batch_rows
    app = QApplication([])
    # Avoid requiring a real external volume or touching any actual library.
    with TemporaryDirectory(prefix="gam-owner-batch-test-") as temp:
        runtime = RuntimeRoot.create(Path(temp) / "runtime", RuntimeConfig("standard", "conservative"),
                                    development_mode=True, confirmed=True)
        gate = RuntimeWorkloadGate.create(runtime, development_mode=True, confirmed=True)
        run = RuntimeFixtureRun.create(runtime, resource_gate=gate, development_mode=True, confirmed=True)
        window = MainWindow(generated_acquisition_mode=True, generated_runtime_run=run,
                            generated_acquisition_resource_gate=gate)
        window.resize(480, 360)
        window.show()
        app.processEvents()
        workspace = window.acquisition_workspace
        batch = workspace.batch
        try:
            assert window.width() <= 480 and window.height() <= 360
            rows = eligible_batch_rows(workspace.driver)
            assert len(rows) == 2
            choices = {row.row.flag.flag_id: candidates[0].candidate_id for row, candidates in rows}
            with pytest.raises(PermissionError):
                batch.start(choices)
            assert not batch.active
            batch.start(choices, confirmed=True)
            assert workspace.tabs.currentWidget() is workspace.library_tab
            if stop_early:
                batch.stop_after_current()
            deadline = monotonic() + 65
            while batch.active and monotonic() < deadline:
                # The same actual native request/extraction must run while the
                # owner sees a different tab.
                workspace.tabs.setCurrentWidget(workspace.library_tab)
                loop = QEventLoop()
                QTimer.singleShot(20, loop.quit)
                loop.exec()
            assert not batch.active, batch.status
            expected = 1 if stop_early else 2
            assert batch.completed == expected, batch.status
            assert workspace.driver.generated.demo.library_unchanged()
            import json
            from hashlib import sha256
            from game_archive_manager.library.generated_library_placement import GeneratedLibraryPlacement
            from game_archive_manager.library.generated_reviewed_library import reopen_reviewed_library
            from game_archive_manager.library.grid_adapter import LibraryGridAdapter
            assert batch.registration is workspace._displayed_registration
            new_run = RuntimeFixtureRun.create(runtime, resource_gate=gate, development_mode=True, confirmed=True)
            fresh = GeneratedLibraryPlacement(new_run, resource_gate=gate, development_mode=True, confirmed=True)
            reopened = reopen_reviewed_library(batch.registration_receipt, fresh, confirmed=True)
            registered = {r["version_id"]: r for r in DigitalArchive(reopened.require_library()).list_verified()
                          if r["origin"] == "application"}
            assert len(registered) == expected
            for index in range(1, expected + 1):
                completion = json.loads((batch.evidence.path / f"completed-{index}.json").read_text())
                record = registered[completion["version_id"]]
                assert record["file_path"] == completion["output"]
                assert record["sha256"] == sha256(Path(record["file_path"]).read_bytes()).hexdigest()
                assert record["hash_matched"] == 1 and completion["source_retained"]
            displayed = LibraryGridAdapter(reopened.require_library()).load()
            assert sum(v["origin"] == "application" for g in displayed for v in g["versions"]) == expected
            assert not workspace.driver.generated.reservations.outstanding
            assert (batch.evidence.path / "runtime-receipt.json").is_file()
            for index in range(1, expected + 1):
                assert (batch.evidence.path / f"download-{index}.json").is_file()
                assert (batch.evidence.path / f"extraction-{index}.json").is_file()
                assert (batch.evidence.path / f"completed-{index}.json").is_file()
            workspace.tabs.setCurrentWidget(workspace.queue_tab)
            assert workspace.queue.table.rowCount() == expected
            if stop_early:
                assert batch.stopped_with_remaining and workspace.batch_start.text() == "Resume Acquisition"
                workspace.batch_start.click()
                deadline = monotonic() + 65
                while batch.active and monotonic() < deadline:
                    loop = QEventLoop()
                    QTimer.singleShot(20, loop.quit)
                    loop.exec()
                assert not batch.active and batch.completed == 1, batch.status
                assert not batch.stopped_with_remaining
                resumed = reopen_reviewed_library(batch.registration_receipt, fresh, confirmed=True)
                records = [x for x in DigitalArchive(resumed.require_library()).list_verified()
                           if x["origin"] == "application"]
                assert len(records) == 2
                assert workspace.driver.generated.demo.library_unchanged()
            assert window.close()
            print("BATCH PASS", batch.status)
        finally:
            if not batch.active:
                window.close()


if __name__ == "__main__":
    _batch_case(sys.argv[1] == "True")



@pytest.mark.parametrize("mode", ["standard", "portable"])
def test_reviewed_title_copy_persists_without_original_write(tmp_path, mode):
    from game_archive_manager.core.runtime_root import RuntimeConfig, RuntimeRoot
    from game_archive_manager.core.runtime_run import RuntimeFixtureRun
    from game_archive_manager.core.runtime_workload_gate import RuntimeWorkloadGate
    from game_archive_manager.library.generated_library_placement import GeneratedLibraryPlacement
    from game_archive_manager.library.generated_title_storage import GeneratedTitleStorage
    from game_archive_manager.library.generated_reviewed_library import save_reviewed_library, reopen_reviewed_library
    from game_archive_manager.library.editor_rename import LibraryTitleEditor
    from game_archive_manager.library.grid_adapter import LibraryGridAdapter
    dev = dict(development_mode=True, confirmed=True)
    runtime = RuntimeRoot.create(tmp_path / "runtime", RuntimeConfig(mode, "conservative"), **dev)
    gate = RuntimeWorkloadGate.create(runtime, **dev)
    run = RuntimeFixtureRun.create(runtime, resource_gate=gate, **dev)
    initial = GeneratedLibraryPlacement(run, resource_gate=gate, **dev)
    source = initial.create_sample(confirmed=True)
    unchanged = source.read_bytes()
    storage = GeneratedTitleStorage(initial, **dev)
    editor = LibraryTitleEditor(storage.snapshot, storage.backups, development_mode=True, storage_context=storage)
    game = next(g for g in LibraryGridAdapter(source).load() if g["title"] == "Generated Adventure")
    preview = editor.preview_rename(game["id"], "Owner-reviewed Adventure")
    editor.rename_game(game["id"], preview.new_title, expected_state=preview.state_token, confirmed=True)
    with pytest.raises(PermissionError):
        save_reviewed_library(storage)
    saved, receipt = save_reviewed_library(storage, confirmed=True)
    assert source.read_bytes() == unchanged and saved.path != source
    storage.cleanup()
    # New run, independent checks and exact persisted receipt, as on restart.
    fresh = GeneratedLibraryPlacement(RuntimeFixtureRun.create(runtime, resource_gate=gate, **dev),
                                      resource_gate=gate, **dev)
    reopened = reopen_reviewed_library(receipt, fresh, confirmed=True)
    assert reopened.path == saved.path
    games = LibraryGridAdapter(reopened.require_library()).load()
    assert any(g["id"] == game["id"] and g["title"] == "Owner-reviewed Adventure" for g in games)
    assert source.read_bytes() == unchanged
    with pytest.raises(ValueError):
        reopen_reviewed_library(tmp_path / "not-receipt.json", fresh, confirmed=True)


@pytest.mark.parametrize("mode", ["standard", "portable"])
def test_confirmed_import_persists_and_prepares_pending(tmp_path, mode):
    from test_generated_import_execution import setup, prepare
    from test_import_mapping import csv_source
    from game_archive_manager.library.generated_reviewed_library import save_imported_library, reopen_reviewed_library
    from game_archive_manager.library.pending_download_review import read_pending_snapshot
    placement, review = setup(tmp_path, mode)
    initial = placement.path.read_bytes()
    source = csv_source(tmp_path, rows=[
        ["No", "Generated Pending Quest", "PS3", "", "", ""],
        ["Yes", "Generated Verified Quest", "PS3", "", "", ""],
    ])
    spreadsheet = source.read_bytes()
    scope, draft = prepare(review, source)
    for row in scope.plan.rows:
        draft.create_new(row.source_row)
    with pytest.raises(PermissionError):
        save_imported_library(scope)
    with pytest.raises(ValueError):
        save_imported_library(scope, confirmed=True)
    scope.execute(draft, confirmed=True)
    saved, receipt = save_imported_library(scope, confirmed=True)
    scope.cleanup()
    review.cleanup()
    reopened = reopen_reviewed_library(receipt, placement, confirmed=True)
    snapshot = read_pending_snapshot(reopened.path, platform="PS3", development_mode=True)
    assert {x.version.title: x.status for x in snapshot.rows} == {
        "Generated Pending Quest": "pending", "Generated Verified Quest": "historical_verified_imported"}
    assert saved.path == reopened.path and placement.path.read_bytes() == initial
    assert source.read_bytes() == spreadsheet


def test_compact_generated_title_menu_saves_into_main_library(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from game_archive_manager.core.runtime_root import RuntimeConfig, RuntimeRoot
    from game_archive_manager.core.runtime_run import RuntimeFixtureRun
    from game_archive_manager.library.generated_library_placement import GeneratedLibraryPlacement
    app = QApplication.instance() or QApplication([])
    dev = dict(development_mode=True, confirmed=True)
    runtime = RuntimeRoot.create(tmp_path / "runtime", RuntimeConfig("standard", "conservative"), **dev)
    placement = GeneratedLibraryPlacement(RuntimeFixtureRun.create(runtime, **dev), **dev)
    source = placement.create_sample(confirmed=True)
    original = source.read_bytes()
    panel = ConnectedLibraryPanel(generated_placement=placement, compact_workspace=True)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **kw: QMessageBox.StandardButton.Ok)
    try:
        assert panel.open_database(source)
        panel.show()
        panel.library_menu.populate()
        action = next(a for a in panel.library_menu._menu.actions() if a.text() == "Edit Titles...")
        action.trigger()
        editor = panel._sandbox_editor
        assert editor is not None and editor.rename_button.isEnabled()
        assert editor.sandbox_actions_menu is not None and editor.merge_button.isHidden()
        editor.new_name.setText("Owner GUI Rename")
        editor.rename_button.click()
        assert any(row[1] == "Owner GUI Rename" for row in editor.service.games())
        editor.save_reviewed_button.click()
        assert panel.library_path != source and source.read_bytes() == original
        assert any(panel.grid.tree.topLevelItem(i).text(0) == "Owner GUI Rename"
                   for i in range(panel.grid.tree.topLevelItemCount()))
        saved = panel.library_path
        fresh = GeneratedLibraryPlacement(RuntimeFixtureRun.create(runtime, **dev), **dev)
        restarted = ConnectedLibraryPanel(generated_placement=fresh, compact_workspace=True)
        try:
            assert restarted.library_path == saved
            assert any(restarted.grid.tree.topLevelItem(i).text(0) == "Owner GUI Rename"
                       for i in range(restarted.grid.tree.topLevelItemCount()))
        finally:
            restarted.close()
    finally:
        panel.close()


def test_inline_import_preserves_review_and_opens_pending_tab(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QMessageBox
    from test_generated_import_execution import setup
    from test_import_mapping import csv_source
    app = QApplication.instance() or QApplication([])
    placement, temporary_review = setup(tmp_path, "standard")
    temporary_review.cleanup()
    original = placement.path.read_bytes()
    source = csv_source(tmp_path, rows=[
        ["No", "Inline Pending Quest", "PS3", "", "", ""],
        ["No", "Inline Skipped Quest", "PS3", "", "", ""],
    ])
    spreadsheet = source.read_bytes()
    panel = ConnectedLibraryPanel(generated_placement=placement, compact_workspace=True)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **kw: QMessageBox.StandardButton.Ok)
    def fail_warning(*args, **kwargs):
        raise AssertionError(str(args[1:]))
    monkeypatch.setattr(QMessageBox, "warning", fail_warning)
    try:
        assert panel.open_database(placement.path)
        panel.show()
        assert panel.open_spreadsheet_import()
        preview = panel._import_dialog
        preview.review.load_file(source)
        first, second = preview.review.session.plan.rows
        preview.review.session.approve_new(first.source_row)
        preview.review.session.skip(second.source_row)
        assert preview.open_execution()
        execution = preview._execution_dialog
        assert execution is not None and not execution.isWindow()
        assert execution.review.draft.decision_for(first.source_row).action == "create_game"
        assert execution.review.draft.decision_for(second.source_row).action == "skip"
        monkeypatch.setattr(execution.review, "_confirm_permanent_import", lambda *a: True)
        assert execution.review.execute_import()
        assert panel.library_path != placement.path and panel._import_dialog is None
        pending = panel.pending_panel
        assert pending is not None
        pending.console.setCurrentText("PS3")
        assert pending.games.count() == 1 and pending.games.item(0).text() == "Inline Pending Quest"
        assert "No authorized source" in pending.summary.text()
        assert placement.path.read_bytes() == original and source.read_bytes() == spreadsheet
    finally:
        panel.close()
