"""Restart classification from independent generated receipts; original files stay untouched."""
from pathlib import Path
from hashlib import sha256
import json
import os
import subprocess
import sys

import pytest

from game_archive_manager.core.runtime_run import RuntimeFixtureRun
from game_archive_manager.library.generated_import_recovery import (
    inspect_interrupted_import, LOG_RE, RESTORE_RE, RESTORED, BACKUP_FILENAME,
    restore_generated_import_backup, verify_generated_import_backup_copy, logical_digest,
)
from game_archive_manager.library.generated_import_recovery_view import candidate_anchors
from test_generated_import_execution import setup, prepare, csv_source

OPT = dict(development_mode=True, confirmed=True, writes_stopped=True)


def files(directory):
    return {p.name: (p.stat().st_ino, sha256(p.read_bytes()).hexdigest())
            for p in directory.iterdir() if p.is_file()}


def fixture(tmp_path, mode="portable"):
    placement, review = setup(tmp_path, mode)
    source = csv_source(tmp_path)
    scope, draft = prepare(review, source)
    draft.create_new(scope.plan.rows[0].source_row)
    return placement, review, source, scope, draft


@pytest.mark.parametrize("phase,expected", [
    ("before_backup", "pre_import_state"),
    ("after_backup", "pre_import_state"),
    ("during_write", "pre_import_state"),
    ("ready_before_commit", "pre_import_state"),
    ("committed_before_completion", "committed"),
    ("completed_before_cleanup", "committed"),
    ("noop_completed", "completed_no_op"),
    ("during_cleanup", "cleanup_started"),
    ("torn_phase_seal", "refused"),
])
def test_restart_inspection_after_abrupt_exit(tmp_path, phase, expected):
    code = r"""
import json, os, sys
from pathlib import Path
from test_generated_import_execution import setup, prepare, csv_source
from game_archive_manager.library import transactional_import
from game_archive_manager.library.generated_import_execution import GeneratedImportExecution
from game_archive_manager.library.generated_import_recovery import ImportRecoveryJournal
from game_archive_manager.library.pre_import_backup import PreImportBackup
root = Path(sys.argv[1]); phase = sys.argv[2]
placement, review = setup(root, 'portable')
source = csv_source(root)
scope, draft = prepare(review, source)
if phase == 'noop_completed':
    draft.skip(scope.plan.rows[0].source_row)
else:
    draft.create_new(scope.plan.rows[0].source_row)
(root / 'fixture.json').write_text(json.dumps(dict(run=placement.run.receipt(),
    target=str(scope.target), original=str(placement.path), source=str(source),
    original_sha=__import__('hashlib').sha256(placement.path.read_bytes()).hexdigest(),
    source_sha=__import__('hashlib').sha256(source.read_bytes()).hexdigest())))
def exit_early(*a, **kw):
    os._exit(87)
if phase == 'before_backup':
    PreImportBackup.create_backup = exit_early
elif phase == 'after_backup':
    transactional_import._create_import_table = exit_early
elif phase == 'during_write':
    original_create = transactional_import._create_import_table
    def interrupted(db):
        original_create(db)
        db.execute("PRAGMA cache_size=10")
        db.execute("CREATE TABLE generated_uncommitted_probe(payload BLOB)")
        for _ in range(256):
            db.execute("INSERT INTO generated_uncommitted_probe VALUES(zeroblob(16384))")
        db.execute("UPDATE games SET title='Uncommitted generated title'")
        os._exit(87)
    transactional_import._create_import_table = interrupted
elif phase == 'ready_before_commit':
    original_ready = ImportRecoveryJournal.ready
    def interrupted(self, db):
        original_ready(self, db)
        os._exit(87)
    ImportRecoveryJournal.ready = interrupted
elif phase == 'committed_before_completion':
    ImportRecoveryJournal.complete = exit_early
elif phase == 'during_cleanup':
    ImportRecoveryJournal.finish_cleanup = exit_early
elif phase == 'torn_phase_seal':
    from game_archive_manager.library import generated_import_recovery as recovery
    original_write = recovery._write_existing
    def interrupted(path, identity, expected, raw):
        if path.name.endswith('.seal.json'):
            os._exit(87)  # slot already changed; seal deliberately not published
        original_write(path, identity, expected, raw)
    recovery._write_existing = interrupted
scope.execute(draft, confirmed=True)
if phase == 'during_cleanup':
    scope.cleanup()
os._exit(87)
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path), phase],
                          env=env, capture_output=True, text=True, timeout=100)
    assert proc.returncode == 87, proc.stdout + proc.stderr
    data = json.loads((tmp_path / "fixture.json").read_text())
    run = RuntimeFixtureRun.reopen(data["run"], development_mode=True)
    target_dir = Path(data["target"]).parent
    anchor, = candidate_anchors(run.runtime)
    assert LOG_RE.fullmatch(anchor.name)
    target_before = files(target_dir) if target_dir.exists() else None
    evidence_dir, = [p for p in run.directory.iterdir() if p.name.startswith("gam-import-receipt-")]
    receipt_before = files(evidence_dir)
    anchor_before = anchor.read_bytes()
    seal, = [x for x in anchor.parent.iterdir() if x.name.endswith(".seal.json")]
    seal_before = seal.read_bytes()
    if phase == "during_write":
        assert "import-target.sqlite3-journal" in target_before
    if expected == "refused":
        with pytest.raises(ValueError, match="phase seal"):
            inspect_interrupted_import(run.runtime, anchor, **OPT)
    else:
        report = inspect_interrupted_import(run.runtime, anchor, **OPT)
        assert report["status"] == expected, report
        assert report["inspection_copy"] is None
        fingerprint = report["backup_restore_evidence_sha256"]
        if phase in ("after_backup", "during_write", "ready_before_commit",
                     "committed_before_completion", "completed_before_cleanup"):
            output, receipt = restore_generated_import_backup(run.runtime, anchor, fingerprint, **OPT)
            assert output.read_bytes() == (target_dir / BACKUP_FILENAME).read_bytes()
            assert verify_generated_import_backup_copy(run.runtime, receipt)["inspection_status"] == expected
        else:
            assert fingerprint is None
            with pytest.raises(ValueError, match="ineligible"):
                restore_generated_import_backup(run.runtime, anchor, "0" * 64, **OPT)
    assert (files(target_dir) if target_dir.exists() else None) == target_before
    assert files(evidence_dir) == receipt_before and anchor.read_bytes() == anchor_before and seal.read_bytes() == seal_before
    assert sha256(Path(data["original"]).read_bytes()).hexdigest() == data["original_sha"]
    assert sha256(Path(data["source"]).read_bytes()).hexdigest() == data["source_sha"]
    assert not [p for p in run.directory.iterdir() if p.name.startswith("gam-import-recovery-")]


@pytest.mark.parametrize("kind", ["target_replaced", "backup_changed", "partial_phase",
                                  "intent_changed", "anchor_changed", "unknown_file", "valid_phase_changed", "seal_changed",
                                  "receipt_slot_replaced", "wrong_runtime", "unconfirmed"])
def test_recovery_refuses_untrusted_evidence(tmp_path, kind):
    placement, review, source, scope, draft = fixture(tmp_path)
    scope.execute(draft, confirmed=True)
    j = scope.recovery_receipt
    runtime = placement.run.runtime
    if kind == "target_replaced":
        old = scope.target.with_name("old.sqlite3")
        scope.target.rename(old)
        scope.target.write_bytes(old.read_bytes())
    elif kind == "backup_changed":
        backup = scope.target.parent / "master_library.pre_import.sqlite3"
        backup.write_bytes(backup.read_bytes() + b"changed")
    elif kind == "partial_phase":
        (j.owned.path / "ready.json").write_bytes(b'{"version":1')
    elif kind == "intent_changed":
        path = j.owned.path / "intent.json"
        path.write_bytes(path.read_bytes() + b" ")
    elif kind == "valid_phase_changed":
        path = j.owned.path / "ready.json"
        value = json.loads(path.read_bytes())
        value["logical_after"] = "0" * 64
        path.write_text(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True))
    elif kind == "seal_changed":
        j.seal_path.write_bytes(j.seal_path.read_bytes() + b" ")
    elif kind == "anchor_changed":
        j.anchor_path.write_bytes(j.anchor_path.read_bytes() + b"\n")
    elif kind == "unknown_file":
        (scope.owned.path / "foreign.db").write_bytes(b"keep me")
    elif kind == "receipt_slot_replaced":
        path = j.owned.path / "ready.json"
        raw = path.read_bytes()
        path.rename(path.with_name("old.json"))
        path.write_bytes(raw)
    elif kind == "wrong_runtime":
        foreign = tmp_path / "foreign"
        foreign.mkdir()
        p2, r2 = setup(foreign, "standard")
        runtime = p2.run.runtime
    snapshot = files(scope.owned.path)
    receipt_snapshot = files(j.owned.path)
    anchor_before = j.anchor_path.read_bytes()
    seal_before = j.seal_path.read_bytes()
    opt = dict(OPT, writes_stopped=False) if kind == "unconfirmed" else OPT
    with pytest.raises((ValueError, PermissionError, OSError, RuntimeError)):
        inspect_interrupted_import(runtime, j.anchor_path, **opt)
    assert files(scope.owned.path) == snapshot
    assert files(j.owned.path) == receipt_snapshot and j.anchor_path.read_bytes() == anchor_before and j.seal_path.read_bytes() == seal_before


def test_successful_receipt_cleanup_and_independent_reopen(tmp_path):
    p, review, source, scope, draft = fixture(tmp_path, "standard")
    original = p.path.read_bytes()
    scope.execute(draft, confirmed=True)
    journal = scope.recovery_receipt
    assert candidate_anchors(p.run.runtime) == (journal.anchor_path,)
    independent = RuntimeFixtureRun.reopen(p.run.receipt(), development_mode=True)
    report = inspect_interrupted_import(independent.runtime, journal.anchor_path, **OPT)
    assert report["status"] == "committed" and report["completion_receipt"]
    assert report["inspection_copy"] is None
    scope.cleanup()
    assert not journal.anchor_path.exists() and not journal.seal_path.exists() and not journal.owned.path.exists()
    assert not scope.owned.path.exists() and p.path.read_bytes() == original
    review.cleanup()


@pytest.mark.parametrize("mode", ["standard", "portable"])
def test_reopened_generated_library_recovery_dialog(tmp_path, mode):
    """Actual generated main-window button on a fresh runtime run, no production DB."""
    code = r"""
from pathlib import Path
import sys
from unittest.mock import patch
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox
from game_archive_manager.app import MainWindow
from game_archive_manager.core.runtime_run import RuntimeFixtureRun
from game_archive_manager.library.generated_import_recovery_view import GeneratedImportRecoveryDialog
from test_generated_import_recovery import fixture, RESTORE_RE, verify_generated_import_backup_copy
root = Path(sys.argv[1]); mode = sys.argv[2]
p, review, source, scope, draft = fixture(root, mode)
scope.execute(draft, confirmed=True)
before = scope.target.read_bytes()
anchor = scope.recovery_receipt.anchor_path
run = RuntimeFixtureRun.reopen(p.run.receipt(), development_mode=True)
new_run = RuntimeFixtureRun.create(run.runtime, development_mode=True, confirmed=True)
app = QApplication([])
window = MainWindow(generated_library_runtime_run=new_run)
panel = window.generated_library_view.connected_panel
window.show()
assert panel.library_path is None
assert "(1)" in panel.import_recovery_button.text()
def exercise(dialog):
    assert not dialog.inspect_button.isEnabled()
    dialog.receipt.setCurrentIndex(1)
    assert dialog.receipt.currentData() == anchor
    assert not dialog.inspect()
    dialog.stopped.setChecked(True)
    assert dialog.inspect_button.isEnabled()
    assert dialog.inspect(), dialog.result.toPlainText()
    assert dialog.last_report["status"] == "committed"
    assert "Committed import detected" in dialog.result.toPlainText()
    assert not dialog.stopped.isChecked()
    assert not dialog.restore_button.isEnabled() and not dialog.restore()
    dialog.stopped.setChecked(True)
    assert dialog.restore_button.isEnabled()
    with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.No):
        assert not dialog.restore()
    assert not dialog.stopped.isChecked()
    assert not [p for p in anchor.parent.iterdir() if RESTORE_RE.fullmatch(p.name)]
    dialog.stopped.setChecked(True)
    with patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
        assert dialog.restore(), dialog.result.toPlainText()
    assert "Verified pre-import copy:" in dialog.result.toPlainText()
    assert not dialog.restore_button.isEnabled()
    assert scope.target.read_bytes() == before
    dialog.reject()
    return QDialog.DialogCode.Rejected
with patch.object(GeneratedImportRecoveryDialog, "exec", exercise):
    assert panel.open_generated_import_recovery()
assert panel.library_path is None and not window.generated_library_placement.path.exists()
receipt, = [p for p in anchor.parent.iterdir() if RESTORE_RE.fullmatch(p.name)]
assert verify_generated_import_backup_copy(run.runtime, receipt)["inspection_status"] == "committed"
scope.cleanup()
assert verify_generated_import_backup_copy(run.runtime, receipt)["inspection_status"] == "committed"
panel._refresh_generated_import_recovery_notice()
assert "(1)" not in panel.import_recovery_button.text()
window.close()
review.cleanup()
print("GUI_RECOVERY_OK", flush=True)
"""
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path), mode],
                          env=env, capture_output=True, text=True, timeout=100)
    assert proc.returncode == 0 and "GUI_RECOVERY_OK" in proc.stdout, proc.stdout + proc.stderr


def test_changed_committed_target_is_uncertain_not_success(tmp_path):
    from contextlib import closing
    import sqlite3
    p, review, source, scope, draft = fixture(tmp_path)
    scope.execute(draft, confirmed=True)
    # Simulated unrelated write to the disposable test target after completion.
    with closing(sqlite3.connect(scope.target)) as db:
        db.execute("UPDATE games SET title='Changed after completion'")
        db.commit()
    original_bytes = scope.target.read_bytes()
    report = inspect_interrupted_import(p.run.runtime, scope.recovery_receipt.anchor_path, **OPT)
    assert report["status"] == "uncertain"
    assert report["backup_restore_evidence_sha256"] is None
    assert Path(report["inspection_copy"]).is_dir()
    assert scope.target.read_bytes() == original_bytes
    scope.cleanup()
    assert scope.retained_directory == scope.owned.path


def _child(tmp_path, code, *args):
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent) + os.pathsep + env.get("PYTHONPATH", "")
    return subprocess.Popen([sys.executable, "-B", "-c", code, str(tmp_path), *map(str, args)],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _wait_for_child(marker, proc):
    import time
    until = time.monotonic() + 90
    while not marker.exists() and proc.poll() is None and time.monotonic() < until:
        time.sleep(.05)
    assert marker.exists(), "Child failed to reach the operation lock."


def test_active_writer_blocks_external_inspection_and_exit_releases_lock(tmp_path):
    code = r"""
import os, sys, time
from pathlib import Path
from test_generated_import_recovery import fixture
from game_archive_manager.library.pre_import_backup import PreImportBackup
root = Path(sys.argv[1])
p, review, source, scope, draft = fixture(root)
(root / 'run.json').write_text(p.run.receipt())
def paused(_):
    # The writer has a durable anchor and holds the OS lock, but has
    # not yet changed the database or created its backup.
    (root / 'ready').touch()
    while True:
        time.sleep(.1)
PreImportBackup.create_backup = paused
scope.execute(draft, confirmed=True)
"""
    proc = _child(tmp_path, code)
    try:
        _wait_for_child(tmp_path / "ready", proc)
        run = RuntimeFixtureRun.reopen((tmp_path / "run.json").read_text(), development_mode=True)
        anchor, = candidate_anchors(run.runtime)
        snapshot = files(anchor.parent)
        before = {p.name for p in run.directory.iterdir()}
        with pytest.raises(RuntimeError, match="operation is active"):
            inspect_interrupted_import(run.runtime, anchor, **OPT)
        assert files(anchor.parent) == snapshot
        assert {p.name for p in run.directory.iterdir()} == before
    finally:
        proc.kill()
        proc.communicate(timeout=20)
    # Actual process death must release the OS lock without deleting evidence.
    report = inspect_interrupted_import(run.runtime, anchor, **OPT)
    assert report["status"] == "pre_import_state"
    assert files(anchor.parent) == snapshot


def test_live_inspector_blocks_cleanup_and_second_inspection(tmp_path):
    p, review, source, scope, draft = fixture(tmp_path)
    scope.execute(draft, confirmed=True)
    j = scope.recovery_receipt
    code = r"""
import sys, time
from pathlib import Path
from game_archive_manager.core.runtime_run import RuntimeFixtureRun
from game_archive_manager.library import generated_import_recovery as recovery
root = Path(sys.argv[1])
run = RuntimeFixtureRun.reopen(sys.argv[2], development_mode=True)
original = recovery._read_artifacts
def paused(*args):
    result = original(*args)
    (root / 'ready').touch()
    while not (root / 'release').exists():
        time.sleep(.05)
    return result
recovery._read_artifacts = paused
report = recovery.inspect_interrupted_import(run.runtime, Path(sys.argv[3]),
    confirmed=True, development_mode=True, writes_stopped=True)
assert report['status'] == 'committed'
"""
    proc = _child(tmp_path, code, p.run.receipt(), j.anchor_path)
    try:
        _wait_for_child(tmp_path / "ready", proc)
        before = files(scope.owned.path), files(j.owned.path), files(j.anchor_path.parent)
        with pytest.raises(RuntimeError, match="operation is active"):
            inspect_interrupted_import(p.run.runtime, j.anchor_path, **OPT)
        scope.cleanup()
        assert scope.retained_directory == scope.owned.path
        assert (files(scope.owned.path), files(j.owned.path), files(j.anchor_path.parent)) == before
        (tmp_path / "release").touch()
        stdout, stderr = proc.communicate(timeout=90)
        assert proc.returncode == 0, stdout + stderr
        assert inspect_interrupted_import(p.run.runtime, j.anchor_path, **OPT)["status"] == "committed"
        assert (files(scope.owned.path), files(j.owned.path), files(j.anchor_path.parent)) == before
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=20)


def test_legacy_unlocked_receipt_is_refused(tmp_path):
    p, review, source, scope, draft = fixture(tmp_path)
    scope.execute(draft, confirmed=True)
    j = scope.recovery_receipt
    value = json.loads(j.anchor_path.read_bytes())
    value["version"] = 1
    j.anchor_path.write_text(json.dumps(value, sort_keys=True, separators=(",", ":")))
    before = files(scope.owned.path), files(j.owned.path), files(j.anchor_path.parent)
    with pytest.raises(ValueError, match="predates operation locking"):
        inspect_interrupted_import(p.run.runtime, j.anchor_path, **OPT)
    assert (files(scope.owned.path), files(j.owned.path), files(j.anchor_path.parent)) == before


def test_unavailable_os_lock_refuses_without_mutating_evidence(tmp_path, monkeypatch):
    p, review, source, scope, draft = fixture(tmp_path)
    scope.execute(draft, confirmed=True)
    j = scope.recovery_receipt
    def unavailable(*args):
        raise OSError("simulated unsupported filesystem locking")
    if os.name == "nt":
        import msvcrt
        monkeypatch.setattr(msvcrt, "locking", unavailable)
    else:
        import fcntl
        monkeypatch.setattr(fcntl, "flock", unavailable)
    before = files(scope.owned.path), files(j.owned.path), files(j.anchor_path.parent)
    with pytest.raises(RuntimeError, match="locking is unavailable"):
        inspect_interrupted_import(p.run.runtime, j.anchor_path, **OPT)
    scope.cleanup()
    assert scope.retained_directory == scope.owned.path
    assert (files(scope.owned.path), files(j.owned.path), files(j.anchor_path.parent)) == before


def test_live_cleanup_blocks_external_inspection(tmp_path):
    code = r"""
import sys, time
from pathlib import Path
from test_generated_import_recovery import fixture
from game_archive_manager.library.generated_import_recovery import ImportRecoveryJournal
root = Path(sys.argv[1])
p, review, source, scope, draft = fixture(root)
scope.execute(draft, confirmed=True)
(root / 'run.json').write_text(p.run.receipt())
(root / 'original.json').write_text(str(p.path))
original = ImportRecoveryJournal.begin_cleanup
def paused(self):
    (root / 'ready').touch()
    while not (root / 'release').exists():
        time.sleep(.05)
    original(self)
ImportRecoveryJournal.begin_cleanup = paused
scope.cleanup()
assert scope.retained_directory is None and not scope.owned.path.exists()
"""
    proc = _child(tmp_path, code)
    try:
        _wait_for_child(tmp_path / "ready", proc)
        run = RuntimeFixtureRun.reopen((tmp_path / "run.json").read_text(), development_mode=True)
        anchor, = candidate_anchors(run.runtime)
        snapshot = files(anchor.parent)
        original = Path((tmp_path / "original.json").read_text())
        original_bytes = original.read_bytes()
        with pytest.raises(RuntimeError, match="operation is active"):
            inspect_interrupted_import(run.runtime, anchor, **OPT)
        assert files(anchor.parent) == snapshot
        (tmp_path / "release").touch()
        stdout, stderr = proc.communicate(timeout=90)
        assert proc.returncode == 0, stdout + stderr
        assert not candidate_anchors(run.runtime)
        assert original.read_bytes() == original_bytes
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=20)


def test_writer_lock_unavailable_retains_untouched_target(tmp_path, monkeypatch):
    p, review, source, scope, draft = fixture(tmp_path)
    before = files(scope.owned.path)
    original = p.path.read_bytes()
    def unavailable(*args):
        raise OSError("simulated unsupported filesystem locking")
    if os.name == "nt":
        import msvcrt
        monkeypatch.setattr(msvcrt, "locking", unavailable)
    else:
        import fcntl
        monkeypatch.setattr(fcntl, "flock", unavailable)
    with pytest.raises(RuntimeError, match="locking is unavailable"):
        scope.execute(draft, confirmed=True)
    assert files(scope.owned.path) == before
    assert scope.retained_directory == scope.owned.path
    assert p.path.read_bytes() == original
    scope.cleanup()
    assert files(scope.owned.path) == before


@pytest.mark.parametrize("mode", ["standard", "portable"])
def test_separate_backup_copy_is_exact_and_independently_reopenable(tmp_path, mode):
    p, review, source, scope, draft = fixture(tmp_path, mode)
    scope.execute(draft, confirmed=True)
    j = scope.recovery_receipt
    runtime = p.run.runtime
    report = inspect_interrupted_import(runtime, j.anchor_path, **OPT)
    fingerprint = report["backup_restore_evidence_sha256"]
    before = (files(scope.owned.path), files(j.owned.path), files(j.anchor_path.parent),
              p.path.read_bytes(), source.read_bytes())
    backup = scope.owned.path / BACKUP_FILENAME
    records = []
    for _ in range(2):
        output, receipt = restore_generated_import_backup(runtime, j.anchor_path, fingerprint, **OPT)
        assert output.name == RESTORED
        assert output.parent.parent == p.run.directory
        assert output.read_bytes() == backup.read_bytes()
        reopened = RuntimeFixtureRun.reopen(p.run.receipt(), development_mode=True)
        value = verify_generated_import_backup_copy(reopened.runtime, receipt)
        assert logical_digest(output) == value["logical_before"]
        assert value["evidence_sha256"] == fingerprint
        records.append((output, receipt, value))
    assert records[0][0] != records[1][0] and records[0][1] != records[1][1]
    assert (files(scope.owned.path), files(j.owned.path),
            {n: v for n, v in files(j.anchor_path.parent).items() if not RESTORE_RE.fullmatch(n)},
            p.path.read_bytes(), source.read_bytes()) == before
    scope.cleanup()
    assert not j.anchor_path.exists()
    for output, receipt, value in records:
        assert verify_generated_import_backup_copy(runtime, receipt) == value
        assert output.exists()


@pytest.mark.parametrize("kind", ["confirmation", "stopped", "dev", "stale_fingerprint", "changed_backup",
                                  "changed_target", "wrong_runtime", "active_lock"])
def test_backup_copy_refuses_changed_or_unconfirmed_evidence(tmp_path, kind):
    from game_archive_manager.library import generated_import_recovery as recovery
    from contextlib import nullcontext, closing
    import sqlite3
    p, review, source, scope, draft = fixture(tmp_path)
    scope.execute(draft, confirmed=True)
    j = scope.recovery_receipt
    runtime = p.run.runtime
    fingerprint = inspect_interrupted_import(runtime, j.anchor_path, **OPT)["backup_restore_evidence_sha256"]
    opt = dict(OPT)
    if kind == "confirmation":
        opt["confirmed"] = False
    elif kind == "stopped":
        opt["writes_stopped"] = False
    elif kind == "dev":
        opt["development_mode"] = False
    elif kind == "stale_fingerprint":
        fingerprint = "0" * 64
    elif kind == "changed_backup":
        path = scope.owned.path / BACKUP_FILENAME
        path.write_bytes(path.read_bytes() + b"changed")
    elif kind == "changed_target":
        with closing(sqlite3.connect(scope.target)) as db:
            db.execute("UPDATE games SET title='Changed after review'")
            db.commit()
    elif kind == "wrong_runtime":
        root = tmp_path / "foreign"
        root.mkdir()
        p2, _ = setup(root, "standard")
        runtime = p2.run.runtime
    before = files(scope.owned.path), files(j.owned.path), files(j.anchor_path.parent)
    lease = recovery._locked_anchor(runtime, j.anchor_path) if kind == "active_lock" else nullcontext()
    with lease:
        with pytest.raises((ValueError, PermissionError, RuntimeError, OSError)):
            restore_generated_import_backup(runtime, j.anchor_path, fingerprint, **opt)
    assert (files(scope.owned.path), files(j.owned.path), files(j.anchor_path.parent)) == before
    assert not [x for x in p.run.directory.iterdir() if x.name.startswith("gam-import-restore-")]


@pytest.mark.parametrize("kind", ["changed_output", "replaced_output", "foreign_file", "torn_receipt", "missing_output",
                                  "wrong_runtime"])
def test_backup_copy_independent_verification_refuses_invalid_evidence(tmp_path, kind):
    p, review, source, scope, draft = fixture(tmp_path)
    scope.execute(draft, confirmed=True)
    j = scope.recovery_receipt
    runtime = p.run.runtime
    fingerprint = inspect_interrupted_import(runtime, j.anchor_path, **OPT)["backup_restore_evidence_sha256"]
    output, receipt = restore_generated_import_backup(runtime, j.anchor_path, fingerprint, **OPT)
    if kind == "changed_output":
        output.write_bytes(output.read_bytes() + b"changed")
    elif kind == "replaced_output":
        old = tmp_path / "old.sqlite3"
        output.rename(old)
        output.write_bytes(old.read_bytes())
    elif kind == "foreign_file":
        (output.parent / "unexpected.txt").write_text("retain")
    elif kind == "torn_receipt":
        receipt.write_bytes(b'{"version":1')
    elif kind == "missing_output":
        output.unlink()
    elif kind == "wrong_runtime":
        root = tmp_path / "foreign"
        root.mkdir()
        p2, _ = setup(root, "standard")
        runtime = p2.run.runtime
    before = files(output.parent), files(receipt.parent)
    with pytest.raises((ValueError, OSError)):
        verify_generated_import_backup_copy(runtime, receipt)
    assert (files(output.parent), files(receipt.parent)) == before


@pytest.mark.parametrize("phase", ["before_receipt", "after_receipt"])
def test_backup_copy_abrupt_exit_retains_evidence(tmp_path, phase):
    p, review, source, scope, draft = fixture(tmp_path)
    scope.execute(draft, confirmed=True)
    j = scope.recovery_receipt
    runtime = p.run.runtime
    fingerprint = inspect_interrupted_import(runtime, j.anchor_path, **OPT)["backup_restore_evidence_sha256"]
    before = files(scope.owned.path), files(j.owned.path), files(j.anchor_path.parent)
    code = r"""
import os, sys
from pathlib import Path
from game_archive_manager.core.runtime_run import RuntimeFixtureRun
from game_archive_manager.library import generated_import_recovery as recovery
run = RuntimeFixtureRun.reopen(sys.argv[2], development_mode=True)
anchor = Path(sys.argv[3]); fingerprint = sys.argv[4]; phase = sys.argv[5]
original = recovery._write_new
def interrupted(path, raw):
    if recovery.RESTORE_RE.fullmatch(path.name):
        if phase == 'after_receipt':
            original(path, raw)
        os._exit(87)
    return original(path, raw)
recovery._write_new = interrupted
recovery.restore_generated_import_backup(run.runtime, anchor, fingerprint,
    development_mode=True, confirmed=True, writes_stopped=True)
"""
    proc = _child(tmp_path, code, p.run.receipt(), j.anchor_path, fingerprint, phase)
    stdout, stderr = proc.communicate(timeout=90)
    assert proc.returncode == 87, stdout + stderr
    folder, = [x for x in p.run.directory.iterdir() if x.name.startswith("gam-import-restore-")]
    output = folder / RESTORED
    assert output.read_bytes() == (scope.owned.path / BACKUP_FILENAME).read_bytes()
    receipts = [x for x in j.anchor_path.parent.iterdir() if RESTORE_RE.fullmatch(x.name)]
    if phase == "after_receipt":
        receipt, = receipts
        assert verify_generated_import_backup_copy(runtime, receipt)["evidence_sha256"] == fingerprint
    else:
        assert not receipts
    assert (files(scope.owned.path), files(j.owned.path),
            {n: v for n, v in files(j.anchor_path.parent).items() if not RESTORE_RE.fullmatch(n)}) == before
    # Actual process death releases the original anchor; a new explicitly
    # confirmed attempt never reuses the previous retained folder.
    other, _ = restore_generated_import_backup(runtime, j.anchor_path, fingerprint, **OPT)
    assert other != output and output.exists()
