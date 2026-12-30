"""Generated ordinary-library title and collection read paths and basic sandbox."""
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
def test_actual_scoped_title_gui(mode):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    with TemporaryDirectory(prefix="gam-title-scoped-") as tmp:
        result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), tmp, mode],
                                env=env, capture_output=True, text=True, timeout=80)
        assert result.returncode == 0 and f"PASS {mode}" in result.stdout, result.stdout + result.stderr


def test_scoped_title_backup_and_snapshot_substitution():
    from game_archive_manager.core.runtime_root import RuntimeConfig, RuntimeRoot
    from game_archive_manager.core.runtime_run import RuntimeFixtureRun
    from game_archive_manager.library.generated_library_placement import GeneratedLibraryPlacement
    from game_archive_manager.library.generated_title_storage import GeneratedTitleStorage
    from game_archive_manager.library.editor_rename import LibraryTitleEditor
    with TemporaryDirectory(prefix="gam-title-store-") as tmp:
        root = Path(tmp).resolve(strict=True)
        runtime = RuntimeRoot.create(root / "runtime", RuntimeConfig("portable", "conservative"), **DEV, **CONFIRM)
        run = RuntimeFixtureRun.create(runtime, **DEV, **CONFIRM)
        placement = GeneratedLibraryPlacement(run, **DEV, **CONFIRM)
        placement.create_sample(confirmed=True)
        original = placement.path.read_bytes()
        store = GeneratedTitleStorage(placement, **DEV, **CONFIRM)
        service = LibraryTitleEditor(store.snapshot, store.backups, storage_context=store, **DEV)
        gid = service.games()[0][0]
        plan = service.preview_rename(gid, "Generated Revised")
        service.rename_game(gid, plan.new_title, expected_state=plan.state_token, confirmed=True)
        old_backup = service.backup_path.with_name("prior-copy.sqlite3")
        service.backup_path.rename(old_backup)
        shutil.copyfile(old_backup, service.backup_path)
        snapshot_before = store.snapshot.read_bytes()
        backup_before = service.backup_path.read_bytes()
        plan = service.preview_rename(gid, "Generated Revised Again")
        with pytest.raises(ValueError, match="backup file identity"):
            service.rename_game(gid, plan.new_title, expected_state=plan.state_token, confirmed=True)
        assert store.snapshot.read_bytes() == snapshot_before
        assert service.backup_path.read_bytes() == backup_before == old_backup.read_bytes()
        store.cleanup()
        assert store.retained_directory == store.owned.path and old_backup.is_file()

        store = GeneratedTitleStorage(placement, **DEV, **CONFIRM)
        service = LibraryTitleEditor(store.snapshot, store.backups, storage_context=store, **DEV)
        gid = service.games()[0][0]
        retained = store.snapshot.with_name("retained-original.sqlite3")
        store.snapshot.rename(retained)
        shutil.copyfile(retained, store.snapshot)
        with pytest.raises(ValueError, match="file identity"):
            service.preview_rename(gid, "No adoption")
        store.cleanup()
        assert store.retained_directory == store.owned.path
        assert store.snapshot.read_bytes() == retained.read_bytes()
        assert placement.path.read_bytes() == original

        store = GeneratedTitleStorage(placement, **DEV, **CONFIRM)
        backup = store.backups / "master_library.pre_edit.sqlite3"
        stage = store.create_backup_stage(backup)
        retained_stage = stage.with_name("retained-stage")
        stage.rename(retained_stage)
        stage.write_bytes(retained_stage.read_bytes())
        with pytest.raises(ValueError, match="backup file identity"):
            store.checked_stage(stage)
        store.discard_stage(stage)
        store.cleanup()
        assert store.retained_directory == store.owned.path
        assert stage.exists() and retained_stage.exists() and not backup.exists()

        store = GeneratedTitleStorage(placement, **DEV, **CONFIRM)
        service = LibraryTitleEditor(store.snapshot, store.backups, storage_context=store, **DEV)
        with store.baseline.open("ab") as stream:
            stream.write(b"unexpected baseline edit")
        with pytest.raises(ValueError, match="baseline bytes changed"):
            service.games()
        store.cleanup()
        assert store.retained_directory == store.owned.path and store.baseline.exists()


def _exercise(root, mode):
    from PySide6.QtWidgets import QApplication, QMessageBox
    from game_archive_manager.app import MainWindow
    from game_archive_manager.core.runtime_root import RuntimeConfig, RuntimeRoot
    from game_archive_manager.core.runtime_run import RuntimeFixtureRun
    from game_archive_manager.library import connected_view, editor_sandbox
    from game_archive_manager.library.editor_rename import LibraryTitleEditor

    runtime = RuntimeRoot.create(root / "runtime", RuntimeConfig(mode, "conservative"), **DEV, **CONFIRM)
    run = RuntimeFixtureRun.create(runtime, **DEV, **CONFIRM)
    app = QApplication([])
    with patch.object(connected_view, "default_development_database", side_effect=AssertionError("project fallback")), \
         patch.object(editor_sandbox, "TemporaryDirectory", side_effect=AssertionError("host editor temp fallback")), \
         patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
        window = MainWindow(generated_library_runtime_run=run, generated_library_legacy_review=True)
        window.show()
        panel = window.generated_library_view.connected_panel
        assert panel.create_development_library()
        placement = window.generated_library_placement
        original = placement.path.read_bytes()
        assert panel.open_title_review()
        inspector = panel._title_review_window
        assert not inspector.development_mode and not inspector.rename_button.isEnabled()
        gid = inspector.service.games()[0][0]
        with pytest.raises(PermissionError):
            inspector.service.rename_game(gid, "No original write", confirmed=True)
        with pytest.raises(ValueError):
            LibraryTitleEditor(placement.path, root / "foreign", storage_context=placement, **DEV)
        assert panel.open_saved_collections()
        collections = panel._packages_window
        assert collections._checked_database() == placement.path
        assert panel.open_title_edit_sandbox()
        editor = panel._sandbox_editor
        store = editor._scoped_storage
        assert store.snapshot.parent.parent == run.directory
        assert editor.transfer_button.isEnabled() and editor.deletion_button.isEnabled()
        assert editor.restoration_button.isEnabled() and editor.merge_button.isEnabled()
        assert editor.duplicate_button.isEnabled() and editor.distinct_button.isEnabled()
        assert editor.session_recovery_button.isEnabled()
        assert editor.recovery_button.isEnabled() and editor.duplicate_recovery_button.isEnabled()
        assert editor.distinct_recovery_button.isEnabled()
        with pytest.raises(PermissionError, match="Advanced operations"):
            editor._check_transfer_target(editor.service.database_path)
        gid = editor.service.games()[0][0]
        plan = editor.service.preview_rename(gid, "Generated New Title")
        result = editor.service.rename_game(gid, plan.new_title, expected_state=plan.state_token, confirmed=True)
        assert result.changed and Path(result.backup_path).parent == store.backups
        first_id = store._backup_id
        alias = editor.service.preview_alias(gid, "Generated New Alias")
        result = editor.service.add_source_alias(gid, alias.source_title, confirmed=True, expected_state=alias.state_token)
        assert result.changed and store._backup_id != first_id
        assert "Generated New Title" in editor.change_report().as_text()
        assert placement.path.read_bytes() == original
        assert editor.close()
        assert store.retained_directory is None and not store.owned.path.exists()
        assert panel._sandbox_editor is None

        # Unknown backup material prevents the next write and suppresses deletion.
        assert panel.open_title_edit_sandbox()
        editor = panel._sandbox_editor
        store = editor._scoped_storage
        gid = editor.service.games()[0][0]
        marker = store.backups / "unfamiliar.bin"
        marker.write_bytes(b"generated unfamiliar backup")
        before = store.snapshot.read_bytes()
        plan = editor.service.preview_rename(gid, "Refused Scope")
        with pytest.raises(ValueError, match="Unfamiliar"):
            editor.service.rename_game(gid, plan.new_title, expected_state=plan.state_token, confirmed=True)
        assert store.snapshot.read_bytes() == before and marker.read_bytes() == b"generated unfamiliar backup"
        assert editor.close()
        assert panel.retained_scoped_titles == [store.owned.path] and marker.exists()
        assert placement.path.read_bytes() == original

        # Both read-only inspectors refuse same-name source replacement.
        prior = placement.path.with_name("retained-source.sqlite3")
        placement.path.rename(prior)
        placement.path.write_bytes(original)
        with pytest.raises(ValueError, match="file identity"):
            inspector.service.games()
        with pytest.raises(ValueError, match="file identity"):
            collections._checked_database()
        assert placement.path.read_bytes() == prior.read_bytes() == original
        assert window.close()
        app.processEvents()
    print(f"PASS {mode}", flush=True)


if __name__ == "__main__":
    _exercise(Path(sys.argv[1]).resolve(strict=True), sys.argv[2])
