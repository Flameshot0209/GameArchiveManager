"""Actual ordinary-library GUI and artwork use an explicitly selected generated run."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

DEV = {"development_mode": True}
CONFIRM = {"confirmed": True}


@pytest.mark.parametrize("mode", ("standard", "portable"))
def test_scoped_library_and_artwork(mode):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    with TemporaryDirectory(prefix="gam-library-placement-") as tmp:
        result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), str(tmp), mode],
                                env=env, capture_output=True, text=True, timeout=80)
        assert result.returncode == 0 and f"PASS {mode}" in result.stdout, result.stdout + result.stderr


def test_scoped_library_launcher_explicit_new_run():
    from game_archive_manager.core.runtime_run import RuntimeFixtureRun
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    with TemporaryDirectory(prefix="gam-library-launch-") as tmp:
        parent = Path(tmp).resolve(strict=True)
        selected = parent / "runtime"
        command = [sys.executable, "-B", "-m", "game_archive_manager.library.generated_library_workspace",
                   "--development-mode", "--runtime-root", str(selected), "--runtime-mode", "portable",
                   "--runtime-profile", "conservative", "--smoke"]

        def launch(args):
            return subprocess.run(args, env=env, capture_output=True, text=True, timeout=40)

        refused = launch(command)
        assert refused.returncode != 0 and not selected.exists()
        performance = command.copy()
        performance[performance.index("conservative")] = "performance"
        refused = launch([*performance, "--confirm-runtime-run"])
        assert refused.returncode != 0 and "Performance profile" in refused.stderr and not selected.exists()
        command += ["--confirm-runtime-run"]

        def run_and_check(args):
            result = launch(args)
            assert result.returncode == 0, result.stdout + result.stderr
            receipt = next(line.split("=", 1)[1] for line in result.stdout.splitlines()
                           if line.startswith("GENERATED_RUNTIME_RECEIPT="))
            path = Path(next(line.split("=", 1)[1] for line in result.stdout.splitlines()
                             if line.startswith("GENERATED_LIBRARY_PATH=")))
            scope = RuntimeFixtureRun.reopen(receipt, **DEV)
            assert path.parent.parent == scope.directory and not path.exists()
            gate_receipt = next(line.split("=", 1)[1] for line in result.stdout.splitlines()
                                if line.startswith("GENERATED_WORKLOAD_RECEIPT=")) + "\n"
            from game_archive_manager.core.runtime_workload_gate import RuntimeWorkloadGate
            gate = RuntimeWorkloadGate.open(scope.runtime, gate_receipt, **DEV, **CONFIRM)
            assert gate.receipt() == gate_receipt
            return scope, gate_receipt

        first, gate_receipt = run_and_check(command)
        before = tuple(sorted(first.directory.iterdir()))
        assert launch(command).returncode != 0
        existing = [*command, "--runtime-id", first.runtime.runtime_id]
        before_runs = tuple(sorted(first.runtime.checked_path("work").iterdir()))
        assert launch(existing).returncode != 0
        assert launch([*existing, "--workload-receipt", gate_receipt + " "]).returncode != 0
        assert tuple(sorted(first.runtime.checked_path("work").iterdir())) == before_runs
        second, repeated = run_and_check([*existing, "--workload-receipt", gate_receipt])
        assert repeated == gate_receipt
        assert second.directory != first.directory and tuple(sorted(first.directory.iterdir())) == before


def test_scoped_artwork_retains_replaced_or_unknown_evidence():
    from game_archive_manager.core.runtime_root import RuntimeConfig, RuntimeRoot
    from game_archive_manager.core.runtime_run import RuntimeFixtureRun
    from game_archive_manager.library.local_artwork_cache import DisposableArtworkCache
    with TemporaryDirectory(prefix="gam-library-cache-") as tmp:
        root = Path(tmp).resolve(strict=True)
        runtime = RuntimeRoot.create(root / "runtime", RuntimeConfig("portable", "conservative"), **DEV, **CONFIRM)
        run = RuntimeFixtureRun.create(runtime, **DEV, **CONFIRM)
        with pytest.raises(PermissionError):
            DisposableArtworkCache(runtime_run=run)

        # Unfamiliar file in owned directory must never be deleted.
        cache = DisposableArtworkCache(runtime_run=run, **DEV)
        original = cache._path.read_bytes()
        unknown = cache._path.parent / "unfamiliar.bin"
        unknown.write_bytes(b"unfamiliar generated evidence")
        cache.close()
        assert cache.retained_directory == unknown.parent
        assert unknown.read_bytes() == b"unfamiliar generated evidence" and cache._path.read_bytes() == original

        # A replacement file with identical bytes must not be adopted.
        cache = DisposableArtworkCache(runtime_run=run, **DEV)
        p = cache._path
        prior = p.with_name("old.sqlite3")
        p.rename(prior)
        shutil.copyfile(prior, p)
        before = p.read_bytes()
        with pytest.raises(ValueError, match="file identity"):
            cache._ensure_open()
        cache.close()
        assert cache.retained_directory == p.parent and p.read_bytes() == prior.read_bytes() == before

        # Even a same-name/same-volume directory with identical contents is
        # not the original workspace; never remove either set of evidence.
        cache = DisposableArtworkCache(runtime_run=run, **DEV)
        directory = cache._path.parent
        prior_dir = directory.with_name("retained-original-directory")
        directory.rename(prior_dir)
        directory.mkdir()
        shutil.copyfile(prior_dir / cache._path.name, cache._path)
        before = cache._path.read_bytes()
        with pytest.raises(ValueError, match="directory changed"):
            cache._ensure_open()
        cache.close()
        assert cache.retained_directory == directory
        assert cache._path.read_bytes() == (prior_dir / cache._path.name).read_bytes() == before

        # Substituting even an unused runtime role stops scoped work and
        # preserves cache contents; a different host TEMP is no fallback.
        cache = DisposableArtworkCache(runtime_run=run, **DEV)
        role = runtime.checked_path("logs")
        retained = role.with_name("logs-retained")
        role.rename(retained)
        role.mkdir()
        before = cache._path.read_bytes()
        with pytest.raises(ValueError, match="identity changed"):
            cache._ensure_open()
        cache.close()
        assert cache.retained_directory == cache._path.parent and cache._path.read_bytes() == before
        role.rmdir()
        retained.rename(role)
        assert run.checked_directory() == run.directory


def _exercise(root, mode):
    from PySide6.QtGui import QColor, QImage
    from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox
    from game_archive_manager.app import MainWindow
    from game_archive_manager.core.runtime_root import RuntimeConfig, RuntimeRoot
    from game_archive_manager.core.runtime_run import RuntimeFixtureRun
    from game_archive_manager.library import connected_view, local_artwork_cache
    from game_archive_manager.library.generated_library_placement import GeneratedLibraryPlacement

    runtime = RuntimeRoot.create(root / "runtime", RuntimeConfig(mode, "conservative"), **DEV, **CONFIRM)
    run = RuntimeFixtureRun.create(runtime, **DEV, **CONFIRM)
    app = QApplication([])
    with pytest.raises(ValueError, match="exactly one"):
        MainWindow(generated_acquisition_mode=True, generated_library_runtime_run=run)
    imagepath = root / "generated.png"
    image = QImage(32, 40, QImage.Format.Format_RGB32)
    image.fill(QColor("#1a63a0"))
    assert image.save(str(imagepath))
    image_bytes = imagepath.read_bytes()

    with patch.object(connected_view, "default_development_database", side_effect=AssertionError("project fallback")), \
         patch.object(local_artwork_cache, "TemporaryDirectory", side_effect=AssertionError("host temp fallback")):
        window = MainWindow(generated_library_runtime_run=run, generated_library_legacy_review=True)
        placement = window.generated_library_placement
        panel = window.generated_library_view.connected_panel
        window.show()
        assert placement.path.parent.parent == run.directory and not placement.path.exists()
        assert panel.library_path is None and not panel.open_button.isEnabled()
        with pytest.raises(PermissionError):
            placement.create_sample()
        assert panel.create_development_library()
        assert placement.require_library() == panel.library_path and panel.artwork_button.isEnabled()
        source = placement.path.read_bytes()
        external = root / "foreign-generated-library.sqlite3"
        external.write_bytes(source)
        assert not panel.open_database(external) and panel.library_path == placement.path
        assert external.read_bytes() == source
        from test_import_mapping import csv_source, xlsx_source
        assert panel.import_button.isEnabled() and panel.open_spreadsheet_import()
        preview = panel._import_dialog.review
        store = preview.storage
        assert not hasattr(preview, "execute_button") and not hasattr(preview, "execute_import")
        assert store.snapshot.parent.parent == run.directory
        csv_path = csv_source(root, rows=[
            ["No", "Generated Adventure", "PS2", "", "", ""],
            ["No", "Generated New Quest", "PS3", "", "", ""],
        ])
        csv_bytes = csv_path.read_bytes()
        db_bytes = placement.path.read_bytes()
        preview.load_file(csv_path)
        plan = preview.session.plan
        assert Path(plan.source_file) == csv_path
        assert len(plan.rows) == 2 and plan.rows[0].resolution == "requires_review"
        assert plan.rows[1].resolution == "proposed_new"
        preview.table.selectRow(1)
        preview.approve_selected()
        assert preview.session.summary().approved_new == 1
        assert csv_path.read_bytes() == csv_bytes and placement.path.read_bytes() == db_bytes
        with pytest.raises(ValueError, match="Exact current"):
            preview.set_plan(__import__("dataclasses").replace(plan))
        # Exercise the actual preview-to-import sandbox action. The first
        # confirmation refuses execution; the second applies a matching and a
        # new-game decision to the isolated target with backup, never the source.
        from PySide6.QtWidgets import QDialog
        from game_archive_manager.library.generated_import_execution_view import ScopedImportExecutionDialog
        from game_archive_manager.library.generated_import_execution import _logical_snapshot
        executed = []
        def exercise_dialog(dialog):
            review_panel = dialog.review
            scope = dialog.scope
            assert scope.target.parent.parent == run.directory
            assert review_panel.source_label.toolTip() == str(csv_path)
            assert review_panel.browse_button.isHidden()
            assert review_panel.draft.summary().unresolved == 2
            from contextlib import closing
            import sqlite3
            with closing(sqlite3.connect(scope.target.as_uri() + "?mode=ro", uri=True)) as db:
                vid, = db.execute("SELECT v.id FROM game_versions v JOIN games g ON g.id=v.game_id "
                                  "WHERE g.title='Generated Adventure' AND v.platform='PS2'").fetchone()
            review_panel.table.selectRow(0)
            review_panel.version_combo.setCurrentIndex(review_panel.version_combo.findData(vid))
            assert review_panel.match_selected()
            review_panel.table.selectRow(1)
            assert review_panel.approve_selected()
            assert review_panel.execute_button.isEnabled()
            with patch.object(review_panel, "_confirm_permanent_import", return_value=False):
                assert not review_panel.execute_import() and not scope._attempted
            before = _logical_snapshot(scope.target)
            with patch.object(review_panel, "_confirm_permanent_import", return_value=True), \
                 patch.object(QMessageBox, "information"):
                assert review_panel.execute_import()
            assert _logical_snapshot(scope.target) != before
            assert _logical_snapshot(scope.target.parent / "master_library.pre_import.sqlite3") == before
            assert review_panel._finalized and not review_panel.execute_import()
            assert placement.path.read_bytes() == db_bytes and csv_path.read_bytes() == csv_bytes
            executed.append(scope)
            dialog.reject()
            return QDialog.DialogCode.Rejected
        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
             patch.object(ScopedImportExecutionDialog, "exec", exercise_dialog):
            assert panel._import_dialog.open_execution()
        assert len(executed) == 1 and not executed[0].owned.path.exists()
        assert panel._import_dialog.review is preview and preview.session.plan is plan
        excel = xlsx_source(root)
        excel_bytes = excel.read_bytes()
        preview.load_file(excel)
        assert preview.session.plan.header_row == 4
        assert Path(preview.session.plan.source_file) == excel
        assert preview.session.summary().approved_new == 0
        assert excel.read_bytes() == excel_bytes
        excel.write_bytes(excel_bytes + b"changed by test")
        preview.table.selectRow(0)
        preview.approve_selected()
        assert preview.session.summary().approved_new == 0
        assert not preview.approve_button.isEnabled()
        panel._import_dialog.reject()
        assert panel._import_dialog is None and panel.import_button.isEnabled()
        assert not store.owned.path.exists() and store.retained_directory is None
        assert placement.path.read_bytes() == db_bytes and csv_path.read_bytes() == csv_bytes

        # Same-byte replacement of a stage refuses review and retains both files.
        assert panel.open_spreadsheet_import()
        preview = panel._import_dialog.review
        store = preview.storage
        preview.load_file(csv_path)
        copied, = [p for p in store.owned.path.iterdir() if p.suffix == ".csv"]
        retained = copied.with_name("retained-original.csv")
        copied.rename(retained)
        copied.write_bytes(retained.read_bytes())
        with pytest.raises(ValueError, match="identity|Unfamiliar"):
            store.checked_plan(preview.session.plan)
        panel._import_dialog.reject()
        assert panel.retained_scoped_imports == [store.owned.path]
        assert copied.read_bytes() == retained.read_bytes() == csv_bytes
        assert placement.path.read_bytes() == db_bytes

        assert panel.title_review_button.isEnabled() and panel.open_title_review()
        assert not panel._title_review_window.development_mode
        assert panel.open_saved_collections()

        with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
            assert panel.open_artwork_review()
            viewer = panel._artwork_review_window
            cache = viewer.cache
            assert cache._path.parent.parent == run.directory
            viewer.version.setCurrentIndex(1)
            with patch.object(QFileDialog, "getOpenFileName", return_value=(str(imagepath), "")):
                assert viewer.choose_image(), viewer.status.text()
            viewer.front.setChecked(True)
            viewer.rights.setChecked(True)
            assert viewer.confirm_assignment(), viewer.status.text()
            assert len(cache.history(viewer.version.currentData())) == 1
            assert viewer.close()
            assert cache.retained_directory is None and not cache._path.parent.exists()
            assert panel._artwork_review_window is None
            assert panel.open_artwork_review()
            retained = panel._artwork_review_window.cache
            marker = retained._path.parent / "do-not-remove.bin"
            marker.write_bytes(b"generated unfamiliar")
            assert panel._artwork_review_window.close()
            assert panel.retained_scoped_artwork == [marker.parent] and marker.read_bytes() == b"generated unfamiliar"

        # Neither ordinary read-only display nor actual artwork writes changed
        # the source database or the explicit local synthetic image.
        assert placement.path.read_bytes() == external.read_bytes() == source
        assert imagepath.read_bytes() == image_bytes
        # Existing file with matching content is never adopted for a new run.
        other = GeneratedLibraryPlacement(run, **DEV, **CONFIRM)
        other.path.write_bytes(source)
        with pytest.raises(FileExistsError):
            other.create_sample(**CONFIRM)
        assert other.path.read_bytes() == source
        # Reject same-name original-source replacement, even with exact bytes.
        retained_source = placement.path.with_name("retained-original.sqlite3")
        placement.path.rename(retained_source)
        placement.path.write_bytes(source)
        assert not panel.refresh()
        assert "identity changed" in panel.connection_status.text()
        assert placement.path.read_bytes() == retained_source.read_bytes() == source
        assert window.close()
        app.processEvents()
    print(f"PASS {mode}", flush=True)


if __name__ == "__main__":
    _exercise(Path(sys.argv[1]).resolve(strict=True), sys.argv[2])
