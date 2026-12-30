"""Scripted HTTP ranges through real fixture worker/checkpoint/resume services."""
from contextlib import closing
from dataclasses import replace

import pytest

from game_archive_manager.library.fixture_http_source import SourceInterruptedError
from game_archive_manager.library.synthetic_transfer import SyntheticTransfer
from game_archive_manager.library.synthetic_resume import GuardedSyntheticResume
from game_archive_manager.library.synthetic_finalization import SyntheticFinalizer
from game_archive_manager.library.transfer_checkpoints import PersistentTransferCheckpoints
from game_archive_manager.library.persistent_job_journal import PersistentJobJournal
from test_cooperative_worker_gate import gate, ready, open_gate
from test_persistent_job_journal import journal
from test_persistent_storage_reservations import store, reopen
from test_storage_reservation import demand
from test_http_fixture_range_reader import reader
from test_fixture_http_source import PAYLOAD, HEAD, interval, head
from test_synthetic_resume import fresh_retry


def transfer(gate, bound, *, checkpointed=True):
    return SyntheticTransfer.create(gate, "one", PAYLOAD, development_mode=True,
                                    checkpointed=checkpointed, range_reader=bound)


def book_for(gate, job):
    return PersistentTransferCheckpoints.open(job.checkpoint_store, gate, PAYLOAD,
                                              development_mode=True)


def steps(start=0, chunk=5):
    return tuple(interval(i, min(chunk, len(PAYLOAD)-i))
                 for i in range(start, len(PAYLOAD), chunk))


def interrupted(gate, journal, store):
    token = ready(journal, store)
    second, _ = interval(5, 5)
    bound, transport = reader(interval(0, 5), (second, SourceInterruptedError("fixture disconnect")))
    job = transfer(gate, bound)
    result = job.run(gate, confirmed=True, chunk_size=5)
    assert result.outcome == "failed" and result.bytes_written == 5
    assert "SourceInterruptedError" in result.error
    assert job.partial_path.read_bytes() == PAYLOAD[:5]
    assert transport.requests == (HEAD, interval(0, 5)[0], second)
    book = book_for(gate, job)
    assert book.inspect().status == "validated_partial"
    assert book.history()[-1].bytes_flushed == 5
    assert store.outstanding == (token,)
    return job, result, token


def test_http_full_worker_progress_after_durable_checkpoint(gate, journal, store):
    token = ready(journal, store)
    script = steps()
    bound, transport = reader(*script)
    job = transfer(gate, bound)
    book = book_for(gate, job)
    assert book.store.source_id == bound.source_id
    observed = []
    def progress(p):
        assert book.history()[-1].bytes_flushed == p.bytes_written
        assert len(transport.requests) == len(observed) + 1
        observed.append(p.bytes_written)
    result = job.run(gate, confirmed=True, chunk_size=5, on_progress=progress)
    assert result.outcome == "completed"
    assert observed == [0, 5, 10, 15, 19]
    assert job.partial_path.read_bytes() == PAYLOAD
    assert transport.requests == (HEAD, *(request for request, _ in script))
    assert book.inspect().status == "validated_complete"
    assert store.outstanding == (token,)


def test_http_interruption_restart_suffix_only_and_finalize(gate, journal, store):
    job, failed, old = interrupted(gate, journal, store)
    token = fresh_retry(gate, journal, store)
    suffix = steps(start=5)
    bound, transport = reader(*suffix)
    assert bound.source_id == job.source_id
    folder = job.partial_path.parent
    del job
    with closing(reopen(store)) as ledger, closing(PersistentJobJournal.open(
            journal.store, ledger, development_mode=True)) as jobs:
        other = open_gate(gate, jobs, ledger)
        book = PersistentTransferCheckpoints.reopen_attempt(
            other, folder, "one", failed.ownership.attempt_id, PAYLOAD,
            development_mode=True)
        worker = GuardedSyntheticResume(book, development_mode=True, range_reader=bound)
        plan = worker.preview(chunk_size=5)
        assert plan.inspection.observed_bytes == 5 and plan.bytes_remaining == 14
        assert transport.requests == (HEAD,)
        result = worker.confirm(plan, confirmed=True)
        assert result.outcome == "completed"
        assert result.ownership.reservation_id == token.reservation_id
        assert transport.requests == (HEAD, *(request for request, _ in suffix))
        assert book.partial_path.read_bytes() == PAYLOAD
        assert book.inspect().status == "validated_complete"
        finalizer = SyntheticFinalizer(book, development_mode=True)
        final = finalizer.confirm(finalizer.preview(), confirmed=True)
        assert final.status == "validated_final"
        assert final.target_path.read_bytes() == PAYLOAD
        assert ledger.outstanding == (token,) and jobs.jobs[0].outcome == "completed"


@pytest.mark.parametrize("failure", ["changed_etag", "wrong_bytes", "ignored_range", "short_body"])
def test_bad_range_preserves_only_previous_durable_bytes(gate, journal, store, failure):
    token = ready(journal, store)
    request, response = interval(5, 5)
    if failure == "changed_etag":
        response = replace(response, headers=tuple(
            (k, '"changed"' if k == "ETag" else v) for k, v in response.headers))
    elif failure == "wrong_bytes":
        response = replace(response, chunks=(b"xxxxx",))
    elif failure == "ignored_range":
        response = replace(response, status=200)
    else:
        response = replace(response, chunks=(b"xxxx",))
    bound, transport = reader(interval(0, 5), (request, response))
    job = transfer(gate, bound)
    result = job.run(gate, confirmed=True, chunk_size=5)
    assert result.outcome == "failed" and result.bytes_written == 5
    assert job.partial_path.read_bytes() == PAYLOAD[:5]
    book = book_for(gate, job)
    assert book.history()[-1].bytes_flushed == 5
    assert book.inspect().status == "validated_partial"
    assert store.outstanding == (token,) and transport.remaining == 0


def test_resume_rejects_changed_identity_and_local_fallback(gate, journal, store):
    job, _, old = interrupted(gate, journal, store)
    token = fresh_retry(gate, journal, store)
    book = book_for(gate, job)
    changed, transport = reader(metadata=head(tag='"changed"'))
    before = journal.history(), store.history(), book.history()
    with pytest.raises(ValueError, match="matching range reader"):
        GuardedSyntheticResume(book, development_mode=True)
    with pytest.raises(ValueError, match="source binding"):
        GuardedSyntheticResume(book, development_mode=True, range_reader=changed)
    assert (journal.history(), store.history(), book.history()) == before
    assert store.outstanding == (token,) and transport.requests == (HEAD,)
    assert job.partial_path.read_bytes() == PAYLOAD[:5]


def test_http_requires_checkpoint_mode_before_creating_fixture(gate, journal, store):
    token = ready(journal, store)
    bound, transport = reader()
    root = gate.store.path.parent
    before = tuple(root.iterdir())
    with pytest.raises(ValueError, match="checkpoint mode"):
        transfer(gate, bound, checkpointed=False)
    assert tuple(root.iterdir()) == before
    assert store.outstanding == (token,) and transport.requests == (HEAD,)


def test_budget_refusal_occurs_before_any_get(gate, journal, store):
    token = ready(journal, store, demand(download=18))
    bound, transport = reader(*steps())
    job = transfer(gate, bound)
    with pytest.raises(ValueError, match="byte budget"):
        job.run(gate, confirmed=True, chunk_size=5)
    assert transport.requests == (HEAD,) and not job.partial_path.exists()
    assert book_for(gate, job).history() == ()
    assert journal.jobs[0].state == "reserved" and store.outstanding == (token,)


def test_cancellation_before_first_get(gate, journal, store):
    token = ready(journal, store)
    bound, transport = reader(*steps())
    job = transfer(gate, bound)
    result = job.run(gate, confirmed=True, chunk_size=5, should_cancel=lambda p: True)
    assert result.outcome == "cancelled" and result.bytes_written == 0
    assert transport.requests == (HEAD,) and not job.partial_path.exists()
    assert book_for(gate, job).inspect().status == "no_output"
    assert store.outstanding == (token,)


def test_interrupted_resume_retains_checkpoint_for_another_retry(gate, journal, store):
    job, _, old = interrupted(gate, journal, store)
    token = fresh_retry(gate, journal, store)
    bad, _ = interval(10, 5)
    bound, transport = reader(interval(5, 5), (bad, SourceInterruptedError("retry disconnected")))
    book = book_for(gate, job)
    worker = GuardedSyntheticResume(book, development_mode=True, range_reader=bound)
    result = worker.confirm(worker.preview(chunk_size=5), confirmed=True)
    assert result.outcome == "failed" and result.bytes_written == 10
    assert book.history()[-1].bytes_flushed == 10
    assert job.partial_path.read_bytes() == PAYLOAD[:10]
    assert store.outstanding == (token,)
    newest = fresh_retry(gate, journal, store)
    suffix = steps(start=10)
    fresh, next_transport = reader(*suffix)
    next_worker = GuardedSyntheticResume(book, development_mode=True, range_reader=fresh)
    result = next_worker.confirm(next_worker.preview(chunk_size=5), confirmed=True)
    assert result.outcome == "completed"
    assert next_transport.requests == (HEAD, *(request for request, _ in suffix))
    assert job.partial_path.read_bytes() == PAYLOAD
    assert store.outstanding == (newest,)
