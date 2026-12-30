"""Scoped merge and recovery lifecycles with only explicitly generated data."""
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
YES = {"confirmed": True}


def _placement(root, mode):
    from game_archive_manager.core.runtime_root import RuntimeConfig, RuntimeRoot
    from game_archive_manager.core.runtime_run import RuntimeFixtureRun
    from game_archive_manager.library.generated_library_placement import GeneratedLibraryPlacement
    runtime = RuntimeRoot.create(root / "runtime", RuntimeConfig(mode, "conservative"), **DEV, **YES)
    run = RuntimeFixtureRun.create(runtime, **DEV, **YES)
    placement = GeneratedLibraryPlacement(run, **DEV, **YES)
    with pytest.raises(ValueError, match="Unknown"):
        placement.create_sample(fixture="unsupported", **YES)
    assert not placement.path.exists()
    placement.create_sample(fixture="merge_review", **YES)
    with pytest.raises(ValueError, match="cannot be changed"):
        placement.create_sample(**YES)
    return placement


def _data(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        tables = tuple(row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")
            if row[0] not in ("sqlite_sequence", "gam_editor_audit") and not row[0].startswith("gam_editor_"))
        return {table: tuple(sorted(db.execute(f'SELECT * FROM "{table}"'), key=repr)) for table in tables}


def _specs(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        pairs = {}
        for kind in ("Ordinary", "Distinct", "Duplicate"):
            title = f"Generated {kind} Adventure"
            rows = tuple(db.execute("SELECT v.game_id,v.id,v.platform FROM game_versions v "
                                    "JOIN games g ON g.id=v.game_id WHERE g.title=?", (title,)))
            source, = (gid for gid, _, platform in rows if platform == "PS2")
            survivor, = (gid for gid, _, platform in rows if platform == "PS3")
            preferred, = (vid for _, vid, platform in rows if platform == "PS3")
            keep = next((vid for gid, vid, platform in rows if gid == survivor and platform == "Wii"), None)
            pairs[kind] = source, survivor, preferred, keep
        removed, = (gid for gid, in db.execute("SELECT id FROM games WHERE title='Generated Removal Quest'"))
        return pairs, removed


def _choose(combo, value):
    if isinstance(value, tuple):
        index = next((i for i in range(combo.count())
                      if combo.itemData(i) and tuple(combo.itemData(i)) == value), -1)
    else:
        index = combo.findData(value)
    assert index >= 0, value
    combo.setCurrentIndex(index)


@pytest.mark.parametrize("mode", ("standard", "portable"))
def test_scoped_merge_and_recovery_gui(mode):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    with TemporaryDirectory(prefix="gam-scoped-merge-") as tmp:
        result = subprocess.run([sys.executable, "-B", str(Path(__file__).resolve()), tmp, mode],
                                env=env, capture_output=True, text=True, timeout=300)
        assert result.returncode == 0 and f"PASS {mode}" in result.stdout, result.stdout + result.stderr


def _exercise(root, mode):
    from PySide6.QtWidgets import QApplication, QMessageBox
    from game_archive_manager.library import editor_sandbox
    app = QApplication([])
    placement = _placement(root, mode)
    original = placement.path.read_bytes()
    initial = _data(placement.path)
    pairs, removed = _specs(placement.path)
    with patch.object(editor_sandbox, "TemporaryDirectory", side_effect=AssertionError("host temp fallback")), \
         patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes), \
         patch.object(QMessageBox, "warning") as warn:
        editor = editor_sandbox.DisposableTitleEditorPanel(placement.path, generated_placement=placement)
        editor.show()
        store = editor._scoped_storage
        path = store.snapshot
        operations = {}
        for kind in ("Ordinary", "Distinct", "Duplicate"):
            source, survivor, preferred, keep = pairs[kind]
            if kind == "Ordinary":
                assert editor.open_logical_game_merge()
                d = editor._merge_dialog
            elif kind == "Distinct":
                assert editor.open_distinct_merge()
                d = editor._distinct_dialog
            else:
                assert editor.open_duplicate_merge()
                d = editor._duplicate_dialog
            _choose(d.source, source)
            _choose(d.survivor, survivor)
            if kind == "Duplicate":
                assert set(d.choices) == {"wii"}
                _choose(d.choices["wii"], keep)
            _choose(d.preferred, preferred)
            previous = path.read_bytes()
            if kind == "Duplicate":
                assert d.review(), d.status.text()
            else:
                assert d.review_merge() and d.execute_button.isEnabled(), d.status.text()
            assert path.read_bytes() == previous
            assert (d.confirm() if kind == "Duplicate" else d.confirm_merge()), d.status.text()
            audit, = editor._session_merge_rows(path, distinct=kind=="Distinct", duplicate=kind=="Duplicate")
            operations[kind] = audit
            data = _data(path)
            assert source not in {row[0] for row in data["games"]}
            assert survivor in {row[0] for row in data["games"]}
            assert placement.path.read_bytes() == original
            print(f"merged {kind}", flush=True)
        assert len(store._operation_backups) == 3
        # Standard exercises dedicated recovery dialogs; Portable exercises
        # their unified dispatch, including separate record restoration.
        if mode == "portable":
            assert editor.open_record_deletion()
            d = editor._deletion_dialog
            _choose(d.game, removed)
            _choose(d.scope, ("whole", None))
            assert d.review() and d.confirm(), d.status.text()
            operations["Removal"], = editor._session_deletion_rows(path)
        for kind, audit in operations.items():
            if mode == "portable":
                assert editor.open_session_recovery()
                d = editor._session_recovery_dialog
                _choose(d.operation, audit)
                assert d.entries[audit].reviewable
                assert d.review(), d.status.text()
                assert d.confirm(), d.status.text()
            elif kind == "Ordinary":
                assert editor.open_merge_recovery()
                d = editor._recovery_dialog
                _choose(d.merge, audit)
                assert d.review_recovery() and d.execute_button.isEnabled(), d.status.text()
                assert d.confirm_recovery(), d.status.text()
            else:
                assert (editor.open_distinct_recovery() if kind == "Distinct" else editor.open_duplicate_recovery())
                d = editor._distinct_recovery_dialog if kind == "Distinct" else editor._duplicate_recovery_dialog
                _choose(d.merge, audit)
                if kind == "Distinct":
                    assert d.review_recovery() and d.execute_button.isEnabled(), d.status.text()
                    assert d.confirm_recovery(), d.status.text()
                else:
                    assert d.review() and d.confirm(), d.status.text()
            print(f"recovered {kind}", flush=True)
        report = editor.change_report()
        assert report.change_count == 0 and len(report.operations) == 2 * len(operations), report.as_text()
        after = _data(path)
        assert all(after[k] == rows for k, rows in initial.items())
        assert all(not rows for k, rows in after.items() if k not in initial)
        assert placement.path.read_bytes() == original
        assert len(store._operation_backups) == 2 * len(operations)
        assert all(p.parent == store.backups for p in store._operation_backups)
        assert all(store.checked_operation_backup(p) == p for p in store._operation_backups)
        assert not warn.called, warn.call_args_list
        assert editor.close() and not store.owned.path.exists()
    app.processEvents()
    print(f"PASS {mode}", flush=True)


def test_scoped_merge_recovery_refuses_replaced_original_backup(tmp_path):
    from game_archive_manager.library.generated_title_storage import GeneratedTitleStorage
    from game_archive_manager.library.logical_game_merge import execute_logical_game_merge
    from game_archive_manager.library.logical_game_merge_preview import preview_logical_game_merge
    from game_archive_manager.library.logical_game_merge_recovery import preview_merge_recovery, execute_merge_recovery
    placement = _placement(tmp_path.resolve(strict=True), "portable")
    original = placement.path.read_bytes()
    store = GeneratedTitleStorage(placement, **DEV, **YES)
    specs, _ = _specs(store.snapshot)
    source, survivor, preferred, _ = specs["Ordinary"]
    plan = preview_logical_game_merge(store.snapshot, source, survivor, preferred_version_id=preferred)
    assert plan.eligible_for_further_review, plan.as_text()
    with pytest.raises(ValueError, match="Exact original"):
        execute_logical_game_merge(store.snapshot, tmp_path, plan, storage_context=store, **DEV, **YES)
    result = execute_logical_game_merge(store.snapshot, store.backups, plan, storage_context=store, **DEV, **YES)
    backup = Path(result.backup_path)
    reviewed = preview_merge_recovery(store.snapshot, backup, result.audit_id)
    before = store.snapshot.read_bytes()
    retained = backup.with_name("retained-original-merge")
    backup.rename(retained)
    shutil.copyfile(retained, backup)
    with pytest.raises(ValueError, match="backup file identity"):
        execute_merge_recovery(store.snapshot, store.backups, reviewed, storage_context=store, **DEV, **YES)
    assert store.snapshot.read_bytes() == before and placement.path.read_bytes() == original
    assert backup.read_bytes() == retained.read_bytes()
    assert len(store._operation_backups) == 1
    store.cleanup()
    assert store.retained_directory == store.owned.path and backup.exists() and retained.exists()


if __name__ == "__main__":
    _exercise(Path(sys.argv[1]).resolve(strict=True), sys.argv[2])
