"""Synthetic final publication, receipts and conservative failure handling."""
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import os

import pytest

from game_archive_manager.library import synthetic_finalization as module
from game_archive_manager.library.synthetic_finalization import SyntheticFinalizer
from game_archive_manager.library.persistent_job_journal import PersistentJobJournal
from game_archive_manager.library.cooperative_worker_gate import WorkerBusyError
from test_cooperative_worker_gate import gate, ready, open_gate
from test_persistent_job_journal import journal, queue
from test_persistent_storage_reservations import store, reopen, release
from test_storage_reservation import demand
from test_transfer_checkpoints import fixture, opened, PAYLOAD
from test_synthetic_resume import prepared


def complete(gate, journal, store, request=None):
    token = ready(journal, store, request)
    transfer = fixture(gate)
    result = transfer.run(gate, confirmed=True, chunk_size=5)
    assert result.outcome == "completed"
    return transfer, opened(transfer, gate), token


def finalizer(book):
    return SyntheticFinalizer(book, development_mode=True)


def test_verified_publication_preserves_partial_and_claim(gate, journal, store):
    transfer, book, token = complete(gate, journal, store)
    worker = finalizer(book)
    before = journal.history(), store.history(), book.history()
    partial_id = module._file_id(transfer.partial_path)
    assert worker.inspect().status == "not_finalized"
    plan = worker.preview()
    assert plan.byte_count == len(PAYLOAD)
    assert plan.sha256 == sha256(PAYLOAD).hexdigest()
    assert not worker.target_path.exists()
    assert (journal.history(), store.history(), book.history()) == before
    report = worker.confirm(plan, confirmed=True)
    assert report.status == "validated_final"
    assert report.byte_count == len(PAYLOAD) and report.sha256 == plan.sha256
    assert worker.target_path.read_bytes() == PAYLOAD
    assert module._file_id(worker.target_path) != partial_id
    assert module._file_id(transfer.partial_path) == partial_id
    assert transfer.partial_path.read_bytes() == PAYLOAD
    assert worker.inspect() == report
    assert set(worker._artifacts()) == {module._INTENT, module._OUTPUT, module._RECEIPT}
    assert (journal.history(), store.history(), book.history()) == before
    assert store.outstanding == (token,)
    with pytest.raises(FileExistsError):
        worker.preview()


def test_publication_after_resume_and_reopen(gate, journal, store):
    transfer, book, resume, old, token = prepared(gate, journal, store)
    result = resume.confirm(resume.preview(chunk_size=3), confirmed=True)
    assert result.outcome == "completed"
    worker = finalizer(book)
    report = worker.confirm(worker.preview(), confirmed=True)
    assert worker.target_path.read_bytes() == PAYLOAD
    with gate.hold() as session:
        session.release_stopped("one", result.ownership.attempt_id,
            reason="Reviewed stopped synthetic copy", writes_stopped=True, confirmed=True)
        session.acknowledge_release("one", result.ownership.attempt_id,
            reason="Reviewed released synthetic claim", confirmed=True)
    with closing(reopen(store)) as ledger, closing(PersistentJobJournal.open(
            journal.store, ledger, development_mode=True)) as jobs:
        other = open_gate(gate, jobs, ledger)
        restored = finalizer(opened(transfer, other))
        assert restored.inspect() == report
        assert not ledger.outstanding and jobs.jobs[0].state == "finished"


@pytest.mark.parametrize("outcome", ["cancelled", "failed_full", "unresolved_full"])
def test_requires_durable_completed_attempt(gate, journal, store, outcome):
    token = ready(journal, store)
    transfer = fixture(gate)
    if outcome == "cancelled":
        transfer.run(gate, confirmed=True, chunk_size=5,
                     should_cancel=lambda p: p.bytes_written >= 10)
    else:
        def interrupt(p):
            if p.bytes_written == len(PAYLOAD):
                if outcome == "unresolved_full":
                    raise KeyboardInterrupt("fixture interruption")
                raise RuntimeError("fixture failure after final chunk")
        if outcome == "unresolved_full":
            with pytest.raises(KeyboardInterrupt):
                transfer.run(gate, confirmed=True, chunk_size=5, on_progress=interrupt)
        else:
            assert transfer.run(gate, confirmed=True, chunk_size=5,
                                on_progress=interrupt).outcome == "failed"
    worker = finalizer(opened(transfer, gate))
    with pytest.raises(ValueError, match="validated complete|recorded completed"):
        worker.preview()
    assert worker._artifacts() == () and store.outstanding == (token,)


def test_output_budget_enforced_separately(gate, journal, store):
    transfer, book, token = complete(gate, journal, store, demand(output=18))
    worker = finalizer(book)
    with pytest.raises(ValueError, match="output byte budget"):
        worker.preview()
    assert not worker.target_path.exists() and store.outstanding == (token,)


def test_released_claim_refuses_new_publication(gate, journal, store):
    transfer, book, token = complete(gate, journal, store)
    release(store, token)
    worker = finalizer(book)
    with pytest.raises(ValueError, match="outstanding completed claim"):
        worker.preview()
    assert worker._artifacts() == ()


@pytest.mark.parametrize("change", ["content", "short", "extra", "replaced", "missing"])
def test_mutated_partial_refuses_confirmation(gate, journal, store, change):
    transfer, book, token = complete(gate, journal, store)
    worker = finalizer(book)
    plan = worker.preview()
    path = transfer.partial_path
    if change == "content":
        with path.open("r+b") as f:
            f.write(b"x")
    elif change == "short":
        with path.open("r+b") as f:
            f.truncate(len(PAYLOAD) - 1)
    elif change == "extra":
        with path.open("ab") as f:
            f.write(b"x")
    else:
        path.rename(path.with_name("preserved-partial"))
        if change == "replaced":
            path.write_bytes(PAYLOAD)
    before = journal.history(), store.history(), book.history()
    with pytest.raises(ValueError, match="validated complete"):
        worker.confirm(plan, confirmed=True)
    assert worker._artifacts() == ()
    assert (journal.history(), store.history(), book.history()) == before
    assert store.outstanding == (token,)


def test_stale_preview_does_not_write(gate, journal, store):
    transfer, book, token = complete(gate, journal, store)
    worker = finalizer(book)
    plan = worker.preview()
    queue(journal, demand(job="other"))
    with pytest.raises(ValueError, match="evidence changed"):
        worker.confirm(plan, confirmed=True)
    assert worker._artifacts() == () and store.outstanding == (token,)


def test_exact_preview_and_opt_in_required(gate, journal, store):
    transfer, book, token = complete(gate, journal, store)
    with pytest.raises(PermissionError):
        SyntheticFinalizer(book)
    worker = finalizer(book)
    plan = worker.preview()
    with pytest.raises(PermissionError):
        worker.confirm(plan, confirmed=1)
    with pytest.raises(ValueError, match="issued finalization preview"):
        worker.confirm(replace(plan), confirmed=True)
    newer = worker.preview()
    with pytest.raises(ValueError, match="issued finalization preview"):
        worker.confirm(plan, confirmed=True)
    with pytest.raises(ValueError, match="issued finalization preview"):
        finalizer(book).confirm(newer, confirmed=True)
    assert worker._artifacts() == () and store.outstanding == (token,)


@pytest.mark.parametrize("artifact", [module._INTENT, module._STAGE, module._OUTPUT,
                                      module._RECEIPT_STAGE, module._RECEIPT])
def test_existing_artifact_never_overwritten(gate, journal, store, artifact):
    transfer, book, token = complete(gate, journal, store)
    worker = finalizer(book)
    plan = worker.preview()
    conflict = worker._path(artifact)
    conflict.write_bytes(b"existing fixture")
    assert worker.inspect().status == "review_required"
    with pytest.raises(FileExistsError):
        worker.confirm(plan, confirmed=True)
    assert conflict.read_bytes() == b"existing fixture"
    assert worker._artifacts() == (artifact,) and store.outstanding == (token,)


def test_publication_race_does_not_overwrite_target(gate, journal, store, monkeypatch):
    transfer, book, token = complete(gate, journal, store)
    worker = finalizer(book)
    plan = worker.preview()
    original = module.os.link
    def collide(stage, target):
        if target == worker.target_path:
            target.write_bytes(b"competing fixture")
        return original(stage, target)
    monkeypatch.setattr(module.os, "link", collide)
    with pytest.raises(FileExistsError):
        worker.confirm(plan, confirmed=True)
    assert worker.target_path.read_bytes() == b"competing fixture"
    assert worker._path(module._STAGE).read_bytes() == PAYLOAD
    assert worker.inspect().status == "review_required"
    assert transfer.partial_path.read_bytes() == PAYLOAD and store.outstanding == (token,)


@pytest.mark.parametrize("stage", ["output_link", "receipt_link", "output_flush", "receipt_flush"])
def test_publication_failures_leave_review_artifacts(gate, journal, store, monkeypatch, stage):
    transfer, book, token = complete(gate, journal, store)
    worker = finalizer(book)
    plan = worker.preview()
    if stage.endswith("link"):
        original = module.os.link
        def fail(src, dst):
            if dst.name == (module._OUTPUT if stage == "output_link" else module._RECEIPT):
                raise OSError("fixture link failure")
            return original(src, dst)
        monkeypatch.setattr(module.os, "link", fail)
    else:
        original = module.os.fsync
        calls = 0
        def fail(fd):
            nonlocal calls
            calls += 1
            if calls == (2 if stage == "output_flush" else 3):
                raise OSError("fixture flush failure")
            return original(fd)
        monkeypatch.setattr(module.os, "fsync", fail)
    with pytest.raises(OSError, match="fixture"):
        worker.confirm(plan, confirmed=True)
    assert worker.inspect().status == "review_required"
    assert worker._path(module._INTENT).is_file()
    assert not worker._path(module._RECEIPT).exists()
    assert transfer.partial_path.read_bytes() == PAYLOAD and store.outstanding == (token,)
    with pytest.raises(FileExistsError):
        worker.preview()


@pytest.mark.parametrize("change", ["output_content", "output_replaced", "receipt", "intent", "extra_link"])
def test_receipt_inspection_never_adopts_changed_output(gate, journal, store, change):
    transfer, book, token = complete(gate, journal, store)
    worker = finalizer(book)
    worker.confirm(worker.preview(), confirmed=True)
    if change == "output_content":
        with worker.target_path.open("r+b") as f:
            f.write(b"x")
    elif change == "output_replaced":
        worker.target_path.rename(worker.target_path.with_name("preserved-output"))
        worker.target_path.write_bytes(PAYLOAD)
    elif change == "receipt":
        worker._path(module._RECEIPT).write_bytes(b"invalid receipt")
    elif change == "intent":
        worker._path(module._INTENT).write_bytes(b"invalid intent")
    else:
        os.link(worker.target_path, worker.target_path.with_name("unexpected-alias"))
    before = journal.history(), store.history(), book.history()
    assert worker.inspect().status == "review_required"
    assert (journal.history(), store.history(), book.history()) == before
    assert transfer.partial_path.read_bytes() == PAYLOAD and store.outstanding == (token,)


def test_cooperative_gate_excludes_preview_and_confirm(gate, journal, store):
    transfer, book, token = complete(gate, journal, store)
    worker = finalizer(book)
    plan = worker.preview()
    with gate.hold():
        with pytest.raises(WorkerBusyError):
            worker.inspect()
        with pytest.raises(WorkerBusyError):
            worker.confirm(plan, confirmed=True)
    assert worker._artifacts() == () and store.outstanding == (token,)
