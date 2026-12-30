"""Durable sealed completion of generated dual transfer bytes."""
from dataclasses import replace
from uuid import uuid4

import pytest

from game_archive_manager.library.synthetic_transfer import inspect_dual_transfer
from game_archive_manager.library.cooperative_worker_gate import AttemptOwnership, WorkerBusyError
from test_dual_engine_lifetime_gate import dual, reopen
from test_dual_engine_synthetic_transfer import prepare, settle, PAYLOAD
from test_dual_engine_attempt_lifecycle import start, finish
from test_dual_engine_planner import plan
from test_persistent_job_journal import journal
from test_persistent_storage_reservations import store


def ready(dual, journal, store):
    worker, _, dc = prepare(dual, journal, store)
    with dual.hold_engine("extract") as left:
        finish(dual, left, start(dual, left, journal, "extract"))
    return worker, dc


def complete(dual, journal, store, release=False):
    worker, dc = ready(dual, journal, store)
    with dual.hold_engine("download") as right:
        result = worker.run_dual(dual, right, plan(journal), confirmed=True, chunk_size=5)
        assert result.outcome == "completed", result.error
        if release:
            settle(dual, right, result.ownership)
    return worker, result, dc


def inspect(gate, worker, owner):
    return inspect_dual_transfer(gate, worker.dual_descriptor, owner, PAYLOAD,
                                 development_mode=True)


@pytest.mark.parametrize("release", [False, True])
def test_sealed_completion_survives_reopen_and_release(dual, journal, store, release):
    worker, result, dc = complete(dual, journal, store, release)
    before = journal.history(), store.history()
    report = inspect(reopen(dual, journal, store), worker, result.ownership)
    assert report.status == "validated_complete", report
    assert report.byte_count == len(PAYLOAD)
    assert report.sha256 == worker.dual_descriptor.sha256
    assert report.partial_path.read_bytes() == PAYLOAD
    assert (journal.history(), store.history()) == before
    assert store.outstanding == (() if release else (dc,))


@pytest.mark.parametrize("change", ["content", "replacement", "missing"])
def test_changed_bytes_or_identity_never_certified(dual, journal, store, change):
    worker, result, dc = complete(dual, journal, store)
    p = worker.partial_path
    if change == "content":
        p.write_bytes(b"x" * len(PAYLOAD))
    else:
        p.rename(p.with_name("preserved-part"))
        if change == "replacement":
            p.write_bytes(PAYLOAD)
    before = journal.history(), store.history()
    report = inspect(dual, worker, result.ownership)
    assert report.status == "review_required" and report.reason
    assert report.outcome == "completed" and report.sha256 is None
    assert (journal.history(), store.history()) == before and store.outstanding == (dc,)


@pytest.mark.parametrize("kind", ["download", "extract"])
def test_busy_engine_refuses_inspection(dual, journal, store, kind):
    worker, result, dc = complete(dual, journal, store)
    before = journal.history(), store.history()
    other = reopen(dual, journal, store)
    with dual.hold_engine(kind):
        with pytest.raises(WorkerBusyError):
            inspect(other, worker, result.ownership)
    assert (journal.history(), store.history()) == before


def test_forged_descriptor_and_wrong_owner_refused(dual, journal, store):
    worker, result, dc = complete(dual, journal, store)
    d, owner = worker.dual_descriptor, result.ownership
    before = journal.history(), store.history()
    with pytest.raises(PermissionError):
        inspect_dual_transfer(dual, d, owner, PAYLOAD)
    with pytest.raises(ValueError):
        inspect_dual_transfer(dual, replace(d, folder_name="../outside"), owner,
                              PAYLOAD, development_mode=True)
    with pytest.raises(ValueError, match="historical download"):
        inspect_dual_transfer(dual, d, replace(owner, attempt_id=str(uuid4())),
                              PAYLOAD, development_mode=True)
    forged = inspect_dual_transfer(dual, replace(d, source_id=str(uuid4())),
                                   owner, PAYLOAD, development_mode=True)
    assert forged.status == "review_required"
    assert (journal.history(), store.history()) == before


@pytest.mark.parametrize("mode", ["cancelled", "interrupted", "stop_failure"])
def test_unresolved_or_incomplete_output_never_certified(dual, journal, store, monkeypatch, mode):
    worker, dc = ready(dual, journal, store)
    original = journal.confirm
    def fail_stop(preview, **kwargs):
        if preview.event.action == "stop":
            raise RuntimeError("Fixture stop failed")
        return original(preview, **kwargs)
    def interrupt(p):
        if mode == "interrupted" and p.bytes_written == 5:
            raise KeyboardInterrupt()
    with dual.hold_engine("download") as right:
        if mode == "cancelled":
            result = worker.run_dual(dual, right, plan(journal), confirmed=True,
                                    chunk_size=5, should_cancel=lambda p: p.bytes_written == 5)
            owner = result.ownership
        else:
            if mode == "stop_failure":
                monkeypatch.setattr(journal, "confirm", fail_stop)
            with pytest.raises(KeyboardInterrupt if mode == "interrupted" else RuntimeError):
                worker.run_dual(dual, right, plan(journal), confirmed=True,
                                chunk_size=5, on_progress=interrupt)
            row = next(j for j in journal.jobs if j.kind == "download")
            owner = AttemptOwnership(job_id=row.demand.job_id, attempt_id=row.attempt_id,
                                     reservation_id=row.reservation_id)
    before = journal.history(), store.history()
    report = inspect(dual, worker, owner)
    assert report.status == "review_required"
    assert (journal.history(), store.history()) == before and store.outstanding == (dc,)
