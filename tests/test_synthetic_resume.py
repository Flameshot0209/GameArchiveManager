"""Guarded retry of synthetic partial files, without real archive inputs."""
from dataclasses import replace
from contextlib import closing

import pytest

from game_archive_manager.library.synthetic_resume import GuardedSyntheticResume
from game_archive_manager.library.transfer_checkpoints import PersistentTransferCheckpoints
from game_archive_manager.library.cooperative_worker_gate import WorkerBusyError
from game_archive_manager.library.persistent_job_journal import PersistentJobJournal
from test_cooperative_worker_gate import gate, ready, open_gate
from test_persistent_job_journal import journal, bind, transition, queue
from test_persistent_storage_reservations import store, reopen, release
from test_transfer_checkpoints import fixture, opened, PAYLOAD


def failed_partial(gate, journal, store, *, interrupted=False):
    token = ready(journal, store)
    transfer = fixture(gate)
    def fail(p):
        if p.bytes_written == 10:
            if interrupted:
                raise KeyboardInterrupt("fixture interruption")
            raise RuntimeError("fixture failure")
    if interrupted:
        with pytest.raises(KeyboardInterrupt):
            transfer.run(gate, confirmed=True, chunk_size=5, on_progress=fail)
        job = journal.jobs[0]
        with gate.hold() as session:
            session.recover_interrupted("one", job.attempt_id,
                reason="Reviewed fixture quiescence", writes_stopped=True, confirmed=True)
    else:
        result = transfer.run(gate, confirmed=True, chunk_size=5, on_progress=fail)
        assert result.outcome == "failed"
    assert transfer.partial_path.read_bytes() == PAYLOAD[:10]
    assert store.outstanding == (token,)
    return transfer, token


def fresh_retry(gate, journal, store):
    previous = journal.jobs[0]
    with gate.hold() as session:
        session.release_stopped("one", previous.attempt_id, reason="Reviewed stopped fixture",
                                writes_stopped=True, confirmed=True)
        session.acknowledge_release("one", previous.attempt_id,
                                    reason="Reviewed released fixture claim", confirmed=True)
        transition(journal, "retry")
        token = bind(journal, store, previous.demand)
    assert token.reservation_id != previous.reservation_id
    return token


def prepared(gate, journal, store, *, interrupted=False):
    transfer, old = failed_partial(gate, journal, store, interrupted=interrupted)
    token = fresh_retry(gate, journal, store)
    book = opened(transfer, gate)
    worker = GuardedSyntheticResume(book, development_mode=True)
    return transfer, book, worker, old, token


@pytest.mark.parametrize("interrupted", [False, True])
def test_resume_only_missing_suffix_with_fresh_owner(gate, journal, store, interrupted):
    transfer, book, worker, old, token = prepared(gate, journal, store, interrupted=interrupted)
    prior = book.history()
    old_identity = prior[-1].output_identity
    baseline = journal.history(), store.history(), book.history()
    plan = worker.preview(chunk_size=4)
    assert plan.inspection.observed_bytes == 10 and plan.bytes_remaining == 9
    assert plan.reservation_id == token.reservation_id
    assert (journal.history(), store.history(), book.history()) == baseline
    progress = []
    def observe(p):
        assert book.history()[-1].bytes_flushed == p.bytes_written
        assert book.history()[-1].ownership.attempt_id == p.attempt_id
        progress.append(p.bytes_written)
    result = worker.confirm(plan, confirmed=True, on_progress=observe)
    assert result.outcome == "completed" and result.error is None
    assert progress == [10, 14, 18, 19]
    assert result.bytes_written == result.total_bytes == len(PAYLOAD)
    assert result.partial_path == transfer.partial_path
    assert transfer.partial_path.read_bytes() == PAYLOAD
    assert result.ownership.attempt_id != prior[-1].ownership.attempt_id
    assert result.ownership.reservation_id == token.reservation_id
    assert book.history()[:len(prior)] == prior
    assert [e.bytes_flushed for e in book.history()[len(prior):]] == progress
    assert all(e.output_identity == old_identity for e in book.history()[1:])
    assert book.inspect().status == "validated_complete"
    assert journal.jobs[0].outcome == "completed" and store.outstanding == (token,)


def test_repeated_pause_and_resume_after_reopening(gate, journal, store):
    transfer, book, worker, _, token = prepared(gate, journal, store)
    first = worker.confirm(worker.preview(chunk_size=3), confirmed=True,
                           should_pause=lambda p: p.bytes_written >= 13)
    assert first.outcome == "interrupted" and first.bytes_written == 13
    assert transfer.partial_path.read_bytes() == PAYLOAD[:13]
    assert store.outstanding == (token,)
    newer = fresh_retry(gate, journal, store)
    with closing(reopen(store)) as ledger, closing(PersistentJobJournal.open(
            journal.store, ledger, development_mode=True)) as jobs:
        other = open_gate(gate, jobs, ledger)
        book = PersistentTransferCheckpoints.reopen_attempt(
            other, transfer.partial_path.parent, "one", first.ownership.attempt_id,
            PAYLOAD, development_mode=True)
        resumed = GuardedSyntheticResume(book, development_mode=True)
        result = resumed.confirm(resumed.preview(chunk_size=2), confirmed=True)
        assert result.outcome == "completed"
        assert result.ownership.reservation_id == newer.reservation_id
        assert transfer.partial_path.read_bytes() == PAYLOAD
        assert len({e.ownership.attempt_id for e in book.history()}) == 3
        assert ledger.outstanding == (newer,)
        assert jobs.jobs[0].state == "stopped"


@pytest.mark.parametrize("change", ["extra", "short", "same_size", "replace", "missing"])
def test_revalidation_refuses_mutated_partial(gate, journal, store, change):
    transfer, book, worker, _, token = prepared(gate, journal, store)
    plan = worker.preview()
    path = transfer.partial_path
    if change == "extra":
        with path.open("ab") as f:
            f.write(b"x")
    elif change == "short":
        with path.open("r+b") as f:
            f.truncate(9)
    elif change == "same_size":
        with path.open("r+b") as f:
            f.write(b"x")
    else:
        path.rename(path.with_name("preserved-original"))
        if change == "replace":
            path.write_bytes(PAYLOAD[:10])
    before = journal.history(), store.history(), book.history()
    with pytest.raises(ValueError, match="validated partial"):
        worker.confirm(plan, confirmed=True)
    assert (journal.history(), store.history(), book.history()) == before
    assert store.outstanding == (token,)


def test_stale_journal_revision_refuses_confirmation(gate, journal, store):
    transfer, book, worker, _, token = prepared(gate, journal, store)
    plan = worker.preview()
    from test_storage_reservation import demand
    queue(journal, demand(job="other"))
    before = journal.history(), store.history(), book.history()
    with pytest.raises(ValueError, match="evidence changed"):
        worker.confirm(plan, confirmed=True)
    assert (journal.history(), store.history(), book.history()) == before
    assert transfer.partial_path.read_bytes() == PAYLOAD[:10] and store.outstanding == (token,)


def test_requires_reviewed_release_and_new_claim(gate, journal, store):
    transfer, token = failed_partial(gate, journal, store)
    book = opened(transfer, gate)
    worker = GuardedSyntheticResume(book, development_mode=True)
    with pytest.raises(ValueError, match="reviewed failed/interrupted retry"):
        worker.preview()
    assert store.outstanding == (token,) and transfer.partial_path.read_bytes() == PAYLOAD[:10]


def test_cancelled_job_is_not_implicitly_retried(gate, journal, store):
    token = ready(journal, store)
    transfer = fixture(gate)
    result = transfer.run(gate, confirmed=True, chunk_size=5,
                          should_cancel=lambda p: p.bytes_written >= 10)
    assert result.outcome == "cancelled"
    worker = GuardedSyntheticResume(opened(transfer, gate), development_mode=True)
    with pytest.raises(ValueError, match="reviewed failed/interrupted retry"):
        worker.preview()
    assert store.outstanding == (token,)


def test_released_fresh_claim_refuses_resume(gate, journal, store):
    transfer, book, worker, _, token = prepared(gate, journal, store)
    release(store, token)
    before = journal.history(), store.history(), book.history()
    with pytest.raises(ValueError, match="fresh outstanding reservation"):
        worker.preview()
    assert (journal.history(), store.history(), book.history()) == before
    assert transfer.partial_path.read_bytes() == PAYLOAD[:10]


def test_exact_preview_and_confirmation_required(gate, journal, store):
    transfer, book, worker, _, token = prepared(gate, journal, store)
    with pytest.raises(PermissionError):
        GuardedSyntheticResume(book)
    plan = worker.preview()
    with pytest.raises(PermissionError):
        worker.confirm(plan, confirmed=1)
    with pytest.raises(ValueError, match="issued resume preview"):
        worker.confirm(replace(plan), confirmed=True)
    newer = worker.preview()
    with pytest.raises(ValueError, match="issued resume preview"):
        worker.confirm(plan, confirmed=True)
    with pytest.raises(ValueError, match="issued resume preview"):
        GuardedSyntheticResume(book, development_mode=True).confirm(newer, confirmed=True)
    assert transfer.partial_path.read_bytes() == PAYLOAD[:10]
    assert store.outstanding == (token,)


def test_resume_binding_failure_retains_unresolved_start(gate, journal, store, monkeypatch):
    transfer, book, worker, _, token = prepared(gate, journal, store)
    plan = worker.preview()
    before = book.history()
    def fail(*args, **kwargs):
        raise OSError("fixture retry binding failure")
    monkeypatch.setattr(book, "record", fail)
    with pytest.raises(OSError, match="retry binding failure"):
        worker.confirm(plan, confirmed=True)
    assert book.history() == before
    assert journal.jobs[0].state == "started" and store.outstanding == (token,)
    assert transfer.partial_path.read_bytes() == PAYLOAD[:10]
    job = journal.jobs[0]
    with gate.hold() as session:
        session.recover_interrupted("one", job.attempt_id, reason="Reviewed stopped fixture",
                                    writes_stopped=True, confirmed=True)
    fresh_retry(gate, journal, store)
    with pytest.raises(ValueError, match="reviewed failed/interrupted retry"):
        worker.preview()


def test_failed_chunk_checkpoint_retains_untrusted_tail(gate, journal, store, monkeypatch):
    transfer, book, worker, _, token = prepared(gate, journal, store)
    plan = worker.preview(chunk_size=3)
    original = book.record
    def fail(session, owner, stream, written):
        if written > 10:
            raise OSError("fixture checkpoint failure")
        return original(session, owner, stream, written)
    monkeypatch.setattr(book, "record", fail)
    result = worker.confirm(plan, confirmed=True)
    assert result.outcome == "failed" and result.bytes_written == 13
    assert transfer.partial_path.read_bytes() == PAYLOAD[:13]
    assert book.history()[-1].bytes_flushed == 10
    assert book.inspect().status == "extra_output"
    assert store.outstanding == (token,)
    fresh_retry(gate, journal, store)
    with pytest.raises(ValueError, match="validated partial"):
        worker.preview()


def test_competing_gate_refuses_preview_and_confirmation(gate, journal, store):
    transfer, book, worker, _, token = prepared(gate, journal, store)
    with gate.hold():
        with pytest.raises(WorkerBusyError):
            worker.preview()
    plan = worker.preview()
    with gate.hold():
        with pytest.raises(WorkerBusyError):
            worker.confirm(plan, confirmed=True)
    assert transfer.partial_path.read_bytes() == PAYLOAD[:10]
    assert store.outstanding == (token,)


@pytest.mark.parametrize("chunk", [0, True, -1, 1.5, 1024*1024+1])
def test_invalid_resume_chunk_refused(gate, journal, store, chunk):
    transfer, book, worker, _, token = prepared(gate, journal, store)
    with pytest.raises(ValueError, match="chunk size"):
        worker.preview(chunk_size=chunk)
    assert transfer.partial_path.read_bytes() == PAYLOAD[:10]
    assert store.outstanding == (token,)
