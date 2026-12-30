"""Generated-only import transactions, source freshness, backup and cleanup."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import csv
import sqlite3

import pytest

from game_archive_manager.core.runtime_root import RuntimeRoot, RuntimeConfig
from game_archive_manager.core.runtime_run import RuntimeFixtureRun
from game_archive_manager.library.generated_library_placement import GeneratedLibraryPlacement
from game_archive_manager.library.generated_import_review import GeneratedImportReviewStorage
from game_archive_manager.library.generated_import_execution import GeneratedImportExecution, _logical_snapshot
from game_archive_manager.library.pre_import_backup import PreImportBackup, BACKUP_FILENAME
from game_archive_manager.library.package_intelligence import HEADINGS
from game_archive_manager.library.transactional_import import execute_approved_import
from test_import_mapping import csv_source, xlsx_source
from test_package_import_coordinator import row

OPT = dict(development_mode=True, confirmed=True)


def setup(tmp, mode):
    runtime = RuntimeRoot.create(tmp / "runtime", RuntimeConfig(mode, "conservative"), **OPT)
    run = RuntimeFixtureRun.create(runtime, **OPT)
    placement = GeneratedLibraryPlacement(run, **OPT)
    placement.create_sample(confirmed=True)
    return placement, GeneratedImportReviewStorage(placement, **OPT)


def query(path, sql, args=()):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(sql, args).fetchall()


def prepare(review, source):
    plan = review.prepare(source)
    scope = GeneratedImportExecution(review, plan, **OPT)
    return scope, scope.create_draft(scope.plan)


@pytest.mark.parametrize("mode", ["standard", "portable"])
@pytest.mark.parametrize("kind", ["csv", "xlsx", "package", "console"])
def test_generated_import_execution_success(tmp_path, mode, kind):
    placement, review = setup(tmp_path, mode)
    original_db = placement.path.read_bytes()
    original_review = _logical_snapshot(review.snapshot)
    if kind == "csv":
        source = csv_source(tmp_path, rows=[
            ["Yes", "Generated Adventure", "PS2", "", "", ""],
            ["No", "Generated New Quest", "PS3", "", "", ""],
        ])
    elif kind == "xlsx":
        source = xlsx_source(tmp_path, rows=[["Yes", "Generated New Quest", "PS3", "Verified"]])
    elif kind == "package":
        source = tmp_path / "package.csv"
        with source.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(HEADINGS)
            writer.writerow(row("Generated Bundle", covered="Generated Alpha | Generated Beta", count="2"))
    else:
        source = csv_source(tmp_path, rows=[
            ["No", "Generated Console Quest", "PS3", "", "", ""],
            ["No", "Generated Console Quest", "Wii", "", "", ""],
        ])
    original_source = source.read_bytes()
    scope, draft = prepare(review, source)
    assert scope.target.parent.parent == placement.run.directory
    assert scope.target != placement.path != review.snapshot
    assert _logical_snapshot(scope.target) == original_review
    for item in scope.plan.rows:
        if kind == "package":
            draft.skip(item.source_row)
        elif item.title_or_package == "Generated Adventure":
            version, = query(scope.target, "SELECT v.id FROM game_versions v JOIN games g "
                            "ON g.id=v.game_id WHERE g.title=? AND v.platform=?",
                            ("Generated Adventure", "PS2"))
            draft.match_version(item.source_row, version[0])
        else:
            draft.create_new(item.source_row)
    with pytest.raises(PermissionError):
        draft.execute(confirmed=True)
    with pytest.raises(PermissionError):
        scope.execute(draft)
    with pytest.raises(PermissionError, match="active generated"):
        execute_approved_import(scope.plan, draft.decisions(), database_path=scope.target,
                                backup_directory=scope.backup_directory, generated_scope=scope)
    if kind in ("package", "console"):
        with pytest.raises(PermissionError):
            scope.execute(draft, confirmed=True)
    result, packages = scope.execute(draft, confirmed=True,
                                    approve_packages=kind == "package", cross_console=kind == "console")
    backup = Path(result.backup_path)
    assert backup == scope.target.parent / BACKUP_FILENAME
    assert _logical_snapshot(backup) == original_review
    assert _logical_snapshot(scope.target) != original_review
    if kind == "package":
        assert packages.created_packages == 1 and packages.linked_members == 2
        assert query(scope.target, "SELECT source_file FROM archive_packages") == [(str(source),)]
    else:
        assert all(x == (str(source),) for x in query(scope.target, "SELECT source_file FROM spreadsheet_import_rows"))
        assert result.created_games == 1
        if kind == "csv":
            assert result.matched_versions == 1 and result.marked_imported_verified == 1
        if kind == "console":
            assert result.added_versions == 1
    assert query(scope.target, "PRAGMA foreign_key_check") == []
    assert placement.path.read_bytes() == original_db and source.read_bytes() == original_source
    assert _logical_snapshot(review.snapshot) == original_review
    with pytest.raises(ValueError, match="unused"):
        scope.execute(draft, confirmed=True)
    scope.cleanup()
    assert not scope.owned.path.exists() and scope.retained_directory is None
    review.cleanup()
    assert not review.owned.path.exists()


@pytest.mark.parametrize("scenario", ["source_changed", "plan_changed", "target_replaced",
                                      "backup_failed", "transaction_failed", "source_during_transaction",
                                      "backup_changed", "all_skipped"])
def test_generated_import_execution_fail_closed(tmp_path, monkeypatch, scenario):
    from game_archive_manager.library import transactional_import
    placement, review = setup(tmp_path, "portable")
    original_db = placement.path.read_bytes()
    source = csv_source(tmp_path)
    original_source = source.read_bytes()
    scope, draft = prepare(review, source)
    before = _logical_snapshot(scope.target)
    number = scope.plan.rows[0].source_row
    if scenario == "all_skipped":
        draft.skip(number)
        result, _ = scope.execute(draft, confirmed=True)
        assert result.skipped == 1 and result.backup_path is None
        assert _logical_snapshot(scope.target) == before
        scope.cleanup()
        assert not scope.owned.path.exists()
    else:
        draft.create_new(number)
        if scenario == "source_changed":
            source.write_bytes(original_source + b"\n")
        elif scenario == "plan_changed":
            scope.plan.column_mapping["title_or_package"] = 99
        elif scenario == "target_replaced":
            moved = scope.target.with_name("retained-original.sqlite3")
            scope.target.rename(moved)
            scope.target.write_bytes(moved.read_bytes())
        elif scenario == "backup_failed":
            def fail(_):
                raise OSError("synthetic backup failure")
            monkeypatch.setattr(PreImportBackup, "create_backup", fail)
        elif scenario == "transaction_failed":
            def fail(db):
                original_create(db)
                db.execute("UPDATE games SET title='Injected before rollback'")
                raise RuntimeError("synthetic transaction failure")
            original_create = transactional_import._create_import_table
            monkeypatch.setattr(transactional_import, "_create_import_table", fail)
        elif scenario == "source_during_transaction":
            original_create = transactional_import._create_import_table
            def changed(db):
                original_create(db)
                source.write_bytes(original_source + b"\n")
            monkeypatch.setattr(transactional_import, "_create_import_table", changed)
        elif scenario == "backup_changed":
            original_backup = PreImportBackup.create_backup
            def changed(self):
                path = original_backup(self)
                with closing(sqlite3.connect(path)) as db:
                    db.execute("UPDATE games SET title='Changed backup title'")
                    db.commit()
                return path
            monkeypatch.setattr(PreImportBackup, "create_backup", changed)
        with pytest.raises((OSError, ValueError, RuntimeError)):
            scope.execute(draft, confirmed=True)
        assert _logical_snapshot(scope.target) == before
        if scenario in ("transaction_failed", "source_during_transaction"):
            assert _logical_snapshot(scope.target.parent / BACKUP_FILENAME) == before
        scope.cleanup()
        if scenario in ("target_replaced", "backup_failed", "transaction_failed", "source_during_transaction", "backup_changed"):
            assert scope.retained_directory == scope.owned.path and scope.target.exists()
        else:
            assert not scope.owned.path.exists()
    assert placement.path.read_bytes() == original_db
    assert source.read_bytes() == (original_source + b"\n" if scenario in ("source_changed", "source_during_transaction") else original_source)
    review.cleanup()


def test_preview_plan_and_forged_scope_refused(tmp_path):
    placement, review = setup(tmp_path, "standard")
    source = csv_source(tmp_path)
    plan = review.prepare(source)
    with pytest.raises(PermissionError):
        GeneratedImportExecution(review, plan)
    with pytest.raises(ValueError, match="Exact current"):
        GeneratedImportExecution(review, replace(plan), **OPT)
    scope = GeneratedImportExecution(review, plan, **OPT)
    draft = scope.create_draft(scope.plan)
    draft.create_new(scope.plan.rows[0].source_row)
    with pytest.raises(PermissionError, match="Exact generated"):
        execute_approved_import(scope.plan, draft.decisions(), database_path=scope.target,
                                backup_directory=scope.backup_directory, generated_scope=object())
    scope.cleanup()
    review.cleanup()


def test_abrupt_exit_preserves_backup_and_sqlite_recovers_generated_target(tmp_path):
    """Exit the process mid-write; reopen only the proven synthetic test copy."""
    import json
    import os
    import subprocess
    import sys
    code = r"""
import json, os, sys
from pathlib import Path
from game_archive_manager.library import transactional_import
from test_generated_import_execution import setup, prepare, csv_source, _logical_snapshot
root = Path(sys.argv[1])
placement, review = setup(root, 'portable')
source = csv_source(root)
scope, draft = prepare(review, source)
draft.create_new(scope.plan.rows[0].source_row)
receipt = root / 'fixture-receipt.json'
receipt.write_text(json.dumps(dict(target=str(scope.target),
    original=str(placement.path), source=str(source),
    before=_logical_snapshot(scope.target),
    source_bytes=source.read_bytes().hex(), original_bytes=placement.path.read_bytes().hex())))
original = transactional_import._create_import_table
def interrupt(db):
    original(db)
    db.execute("PRAGMA cache_size=10")
    db.execute("CREATE TABLE generated_uncommitted_probe(payload BLOB)")
    # Force dirty pages to spill so a recovery journal protects on-disk data.
    for _ in range(256):
        db.execute("INSERT INTO generated_uncommitted_probe VALUES(zeroblob(16384))")
    db.execute("UPDATE games SET title='Uncommitted generated title'")
    os._exit(87)
transactional_import._create_import_table = interrupt
scope.execute(draft, confirmed=True)
raise AssertionError('Expected abrupt exit')
"""
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run([sys.executable, "-B", "-c", code, str(tmp_path)],
                          env=env, capture_output=True, text=True, timeout=90)
    assert proc.returncode == 87, proc.stdout + proc.stderr
    receipt = json.loads((tmp_path / "fixture-receipt.json").read_text())
    target = Path(receipt["target"])
    original = Path(receipt["original"])
    source = Path(receipt["source"])
    assert target.is_relative_to(tmp_path) and original.is_relative_to(tmp_path)
    assert target.parent.name.startswith("gam-import-execution-") and target != original
    backup = target.parent / BACKUP_FILENAME
    journal = target.with_name(target.name + "-journal")
    assert journal.is_file() and journal.stat().st_size > 512
    assert _logical_snapshot(backup) == receipt["before"]
    # SQLite itself rolls the hot journal back. No generated app restart
    # admission or user restore flow is asserted by this fixture.
    with closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='generated_uncommitted_probe'").fetchall()
    assert _logical_snapshot(target) == receipt["before"]
    assert original.read_bytes().hex() == receipt["original_bytes"]
    assert source.read_bytes().hex() == receipt["source_bytes"]
