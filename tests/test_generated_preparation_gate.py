"""Bound generated preparation and actual title writes share admission."""
from pathlib import Path

import pytest

from game_archive_manager.core.runtime_root import RuntimeRoot, RuntimeConfig
from game_archive_manager.core.runtime_run import RuntimeFixtureRun
from game_archive_manager.core.runtime_workload_gate import RuntimeWorkloadGate, WorkloadBusyError
from game_archive_manager.library.generated_library_placement import GeneratedLibraryPlacement
from game_archive_manager.library.generated_import_review import GeneratedImportReviewStorage
from game_archive_manager.library.generated_import_execution import GeneratedImportExecution
from game_archive_manager.library.generated_title_storage import GeneratedTitleStorage
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from game_archive_manager.library.version_transfer import execute_version_transfer
from game_archive_manager.library.version_transfer_preview import preview_version_transfer
from test_import_mapping import csv_source
from test_runtime_advanced_title_placement import _ids, _rows

DEV = {"development_mode": True, "confirmed": True}


def test_bound_generated_preparation_and_writers_refuse_while_capacity_held(tmp_path):
    parent = tmp_path.resolve(strict=True)
    root = RuntimeRoot.create(parent / "runtime", RuntimeConfig("portable", "conservative"), **DEV)
    gate = RuntimeWorkloadGate.create(root, **DEV)
    run = RuntimeFixtureRun.create(root, resource_gate=gate, **DEV)
    placement = GeneratedLibraryPlacement(run, resource_gate=gate, **DEV)
    with gate.hold("download", **DEV):
        with pytest.raises(WorkloadBusyError):
            placement.create_sample(confirmed=True)
        assert not placement.path.exists()
    placement.create_sample(confirmed=True)
    original = placement.path.read_bytes()
    prior = set(run.directory.iterdir())
    with gate.hold("download", **DEV):
        for factory in (GeneratedTitleStorage, GeneratedImportReviewStorage):
            with pytest.raises(WorkloadBusyError):
                factory(placement, **DEV)
        assert set(run.directory.iterdir()) == prior
    review = GeneratedImportReviewStorage(placement, **DEV)
    source = csv_source(parent)
    source_before = source.read_bytes()
    before = tuple(review.owned.path.iterdir())
    with gate.hold("download", **DEV):
        with pytest.raises(WorkloadBusyError):
            review.prepare(source)
        assert tuple(review.owned.path.iterdir()) == before and review.plan is None
    plan = review.prepare(source)
    prior = set(run.directory.iterdir())
    with gate.hold("download", **DEV):
        with pytest.raises(WorkloadBusyError):
            GeneratedImportExecution(review, plan, **DEV)
        assert set(run.directory.iterdir()) == prior
    scope = GeneratedImportExecution(review, plan, **DEV)
    assert scope.target.exists()
    store = GeneratedTitleStorage(placement, **DEV)
    sender, dest, moving = _ids(store.snapshot)
    transfer = preview_version_transfer(store.snapshot, sender, dest, moving)
    assert transfer.eligible_for_further_review
    editor = LibraryTitleEditor(store.snapshot, store.backups, development_mode=True, storage_context=store)
    before = store.snapshot.read_bytes()
    with gate.hold("download", **DEV):
        with pytest.raises(WorkloadBusyError):
            execute_version_transfer(store.snapshot, store.backups, transfer, storage_context=store, **DEV)
        with pytest.raises(WorkloadBusyError):
            editor.rename_game(dest, "Generated Renamed Racing", confirmed=True)
        assert store.snapshot.read_bytes() == before and not tuple(store.backups.iterdir())
    execute_version_transfer(store.snapshot, store.backups, transfer, storage_context=store, **DEV)
    assert next(row for row in _rows(store.snapshot) if row[0] == moving)[1] == dest
    assert editor.rename_game(dest, "Generated Renamed Racing", confirmed=True).changed
    assert placement.path.read_bytes() == original and source.read_bytes() == source_before
    with gate.hold("import", **DEV):
        assert _rows(store.snapshot)
