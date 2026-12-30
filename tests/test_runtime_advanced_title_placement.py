"""Scoped actual UI and operation backup fault injection; generated data only."""
from contextlib import closing
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

DEV = {"development_mode": True}
CONFIRM = {"confirmed": True}


def _placement(root, mode):
    from game_archive_manager.core.runtime_root import RuntimeConfig, RuntimeRoot
    from game_archive_manager.core.runtime_run import RuntimeFixtureRun
    from game_archive_manager.library.generated_library_placement import GeneratedLibraryPlacement
    runtime = RuntimeRoot.create(root / "runtime", RuntimeConfig(mode, "conservative"), **DEV, **CONFIRM)
    run = RuntimeFixtureRun.create(runtime, **DEV, **CONFIRM)
    placement = GeneratedLibraryPlacement(run, **DEV, **CONFIRM)
    placement.create_sample(**CONFIRM)
    return placement


def _rows(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return tuple(db.execute("SELECT id,game_id,platform,edition,is_preferred FROM game_versions ORDER BY id"))


def _ids(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        games = {title: gid for gid, title in db.execute("SELECT id,title FROM games")}
    source, dest = games["Generated Adventure"], games["Generated Racing"]
    moving = next(row[0] for row in _rows(path) if row[1] == source and row[2] == "Wii")
    return source, dest, moving


def _choose(combo, value):
    if isinstance(value, tuple):
        index = next((i for i in range(combo.count())
                      if combo.itemData(i) and tuple(combo.itemData(i)) == value), -1)
    else:
        index = combo.findData(value)
    assert index >= 0, value
    combo.setCurrentIndex(index)


@pytest.mark.parametrize("mode", ("standard", "portable"))
def test_actual_scoped_advanced_title_gui(mode):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    with TemporaryDirectory(prefix="gam-advanced-title-") as tmp:
        result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), tmp, mode],
                                env=env, capture_output=True, text=True, timeout=150)
        assert result.returncode == 0 and f"PASS {mode}" in result.stdout, result.stdout + result.stderr


def _exercise(root, mode):
    from PySide6.QtWidgets import QApplication, QMessageBox
    from game_archive_manager.library import editor_sandbox
    app = QApplication([])
    placement = _placement(root, mode)
    original = placement.path.read_bytes()
    initial = _rows(placement.path)
    source, dest, moving = _ids(placement.path)
    with patch.object(editor_sandbox, "TemporaryDirectory", side_effect=AssertionError("host temp fallback")), \
         patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
         patch.object(QMessageBox, "warning") as warn:
        editor = editor_sandbox.DisposableTitleEditorPanel(placement.path, generated_placement=placement)
        editor.show()
        store = editor._scoped_storage
        assert editor.open_version_transfer()
        dialog = editor._transfer_dialog
        for widget, value in ((dialog.source, source), (dialog.version, moving), (dialog.destination, dest)):
            _choose(widget, value)
        assert dialog.review_transfer(), dialog.status.text()
        assert dialog.preview.eligible_for_further_review, dialog.details.toPlainText()
        assert dialog.confirm_transfer(), dialog.status.text()
        backups = tuple(store._operation_backups)
        assert len(backups) == 1 and ".pre_transfer." in backups[0].name
        assert _rows(store.checked_operation_backup(backups[0])) == initial
        expected = tuple((vid, dest if vid == moving else gid, platform, edition, preferred)
                         for vid, gid, platform, edition, preferred in initial)
        assert _rows(store.snapshot) == expected
        assert editor.change_report().operations
        assert placement.path.read_bytes() == original
        assert editor.close() and not store.owned.path.exists()

        editor = editor_sandbox.DisposableTitleEditorPanel(placement.path, generated_placement=placement)
        store = editor._scoped_storage
        assert editor.open_record_deletion()
        dialog = editor._deletion_dialog
        _choose(dialog.game, source)
        _choose(dialog.scope, ("version", moving))
        assert dialog.review(), dialog.status.text()
        assert dialog.confirm(), dialog.status.text()
        assert _rows(store.snapshot) == tuple(row for row in initial if row[0] != moving)
        backup, = store._operation_backups
        assert ".pre_deletion." in backup.name
        assert _rows(store.checked_operation_backup(backup)) == initial
        assert editor.open_record_restoration()
        dialog = editor._restoration_dialog
        assert dialog.deletion.count() == 2
        dialog.deletion.setCurrentIndex(1)
        assert dialog.review(), dialog.status.text()
        assert dialog.confirm(), dialog.status.text()
        assert _rows(store.snapshot) == initial
        assert len(store._operation_backups) == 2
        assert any(".pre_recovery." in p.name for p in store._operation_backups)
        assert len(editor.change_report().operations) == 2
        assert placement.path.read_bytes() == original
        assert editor.close() and not store.owned.path.exists()
        assert not warn.called, warn.call_args_list

        # Substitute identical bytes after the user reviews and confirms a restoration.
        editor = editor_sandbox.DisposableTitleEditorPanel(placement.path, generated_placement=placement)
        store = editor._scoped_storage
        assert editor.open_record_deletion()
        dialog = editor._deletion_dialog
        _choose(dialog.game, source)
        _choose(dialog.scope, ("version", moving))
        assert dialog.review() and dialog.confirm()
        backup, = store._operation_backups
        prior = backup.with_name("retained-original-backup")
        assert editor.open_record_restoration()
        dialog = editor._restoration_dialog
        dialog.deletion.setCurrentIndex(1)
        assert dialog.review()
        before = store.snapshot.read_bytes()

        def substitute(*args):
            backup.rename(prior)
            shutil.copyfile(prior, backup)
            return QMessageBox.StandardButton.Yes

        with patch.object(QMessageBox, "question", side_effect=substitute):
            assert not dialog.confirm()
        assert store.snapshot.read_bytes() == before
        assert "identity" in dialog.status.text()
        assert backup.read_bytes() == prior.read_bytes() and len(store._operation_backups) == 1
        assert placement.path.read_bytes() == original
        assert editor.close() and store.retained_directory == store.owned.path
        assert prior.exists() and backup.exists() and warn.called
    app.processEvents()
    print(f"PASS {mode}", flush=True)


def test_scoped_advanced_backup_mutation_rolls_back_and_retains_evidence(tmp_path, monkeypatch):
    from game_archive_manager.library.generated_title_storage import GeneratedTitleStorage
    from game_archive_manager.library import version_transfer
    from game_archive_manager.library.version_transfer_preview import preview_version_transfer
    placement = _placement(tmp_path.resolve(strict=True), "portable")
    original = placement.path.read_bytes()
    store = GeneratedTitleStorage(placement, **DEV, **CONFIRM)
    initial = _rows(store.snapshot)
    source, dest, moving = _ids(store.snapshot)
    plan = preview_version_transfer(store.snapshot, source, dest, moving)
    assert plan.eligible_for_further_review, plan.as_text()
    # A caller must not bypass exact placement with an unrelated directory.
    with pytest.raises(ValueError, match="Exact original"):
        version_transfer.execute_version_transfer(store.snapshot, tmp_path, plan,
                                                  storage_context=store, **DEV, **CONFIRM)
    assert not tuple(store.backups.iterdir())
    original_audit = version_transfer._record_audit

    def mutate(db, audit):
        original_audit(db, audit)
        backup, = store._operation_backups
        with backup.open("ab") as stream:
            stream.write(b"unexpected in-place evidence change")

    monkeypatch.setattr(version_transfer, "_record_audit", mutate)
    with pytest.raises(ValueError, match="operation backup bytes changed"):
        version_transfer.execute_version_transfer(store.snapshot, store.backups, plan,
                                                  storage_context=store, **DEV, **CONFIRM)
    assert _rows(store.snapshot) == initial
    assert placement.path.read_bytes() == original
    backup, = store._operation_backups
    assert backup.read_bytes().endswith(b"unexpected in-place evidence change")
    store.cleanup()
    assert store.retained_directory == store.owned.path and backup.exists()


def test_scoped_pending_operation_backup_replacement_is_not_removed(tmp_path, monkeypatch):
    from game_archive_manager.library.generated_title_storage import GeneratedTitleStorage
    from game_archive_manager.library import version_transfer
    from game_archive_manager.library.version_transfer_preview import preview_version_transfer
    from game_archive_manager.library.pre_import_backup import PreImportBackup
    placement = _placement(tmp_path.resolve(strict=True), "portable")
    source_bytes = placement.path.read_bytes()
    store = GeneratedTitleStorage(placement, **DEV, **CONFIRM)
    initial = _rows(store.snapshot)
    source, dest, moving = _ids(store.snapshot)
    plan = preview_version_transfer(store.snapshot, source, dest, moving)
    original_validate = PreImportBackup._validate
    substituted = []

    def replace(path):
        result = original_validate(path)
        if Path(path).parent == store.backups:
            path = Path(path)
            retained = path.with_name("retained-original-stage")
            path.rename(retained)
            shutil.copyfile(retained, path)
            substituted.extend((path, retained))
        return result

    monkeypatch.setattr(PreImportBackup, "_validate", staticmethod(replace))
    with pytest.raises(ValueError, match="backup file identity"):
        version_transfer.execute_version_transfer(store.snapshot, store.backups, plan,
                                                  storage_context=store, **DEV, **CONFIRM)
    assert len(substituted) == 2 and not store._operation_backups
    assert _rows(store.snapshot) == initial and placement.path.read_bytes() == source_bytes
    assert substituted[0].read_bytes() == substituted[1].read_bytes()
    store.cleanup()
    assert store.retained_directory == store.owned.path
    assert all(p.exists() for p in substituted)


if __name__ == "__main__":
    _exercise(Path(sys.argv[1]).resolve(strict=True), sys.argv[2])
