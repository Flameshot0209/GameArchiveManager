"""Successive explicitly reviewed synthetic batches and fail-closed boundaries."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

import pytest

from game_archive_manager.library import dual_engine_queue_session as queue_module
from game_archive_manager.library.dual_engine_queue_session import ReviewedQueueSession
from game_archive_manager.library.synthetic_transfer import SyntheticTransfer
from game_archive_manager.library.synthetic_extraction import SyntheticExtraction
from game_archive_manager.library.storage_reservation import ByteBudget, StorageDemand
from test_dual_engine_lifetime_gate import dual, reopen
from test_dual_engine_planner import reserve, request
from test_dual_engine_synthetic_extraction import prepare, DOWNLOAD_BYTES, ZIP_BYTES
from test_persistent_job_journal import journal, queue
from test_persistent_storage_reservations import store
from test_storage_reservation import A, B, SA, SB


def session(dual, workers, limit=4):
    return ReviewedQueueSession(dual, workers, max_batches=limit,
                                development_mode=True, chunk_size=5)


def extra_pair(dual, journal, store):
    d = StorageDemand("download2", ByteBudget(A, len(DOWNLOAD_BYTES)),
                      ByteBudget(A, 0), ByteBudget(A, 0))
    x = StorageDemand("extract2", ByteBudget(B, 0), ByteBudget(B, 10), ByteBudget(B, 10))
    dc = reserve(journal, store, d, "download", (SA,))
    xc = reserve(journal, store, x, "extract", (SB,))
    dl = SyntheticTransfer.create_dual(dual, d.job_id, DOWNLOAD_BYTES, development_mode=True)
    ex = SyntheticExtraction.create_dual(dual, x.job_id, ZIP_BYTES, development_mode=True)
    return dl, ex, dc, xc


def settle(q, **kwargs):
    preview = q.review_settlement()
    options = dict(reason="Fixture workers joined", confirmed=True, writes_stopped=True)
    options.update(kwargs)
    return q.confirm_settlement(preview, **options)


def test_successive_two_worker_batches(dual, journal, store):
    dl, ex, dc, xc = prepare(dual, journal, store)
    dl2, ex2, dc2, xc2 = extra_pair(dual, journal, store)
    q = session(dual, (ex2, dl, ex, dl2))
    first = q.review_next()
    assert first.job_ids == ("download", "extract")
    assert first.batch_number == 1
    batch = q.run_next(first, confirmed=True)
    assert q.phase == "awaiting_settlement"
    assert all(a.result.outcome == "completed" for a in batch.attempts)
    assert store.outstanding == (dc, xc, dc2, xc2)
    with pytest.raises(RuntimeError, match="not ready"):
        q.review_next()
    settle(q)
    assert store.outstanding == (dc2, xc2)
    second = q.review_next()
    assert second.job_ids == ("download2", "extract2")
    assert second.batch_number == 2
    q.run_next(second, confirmed=True)
    settle(q)
    assert q.review_next().status == "complete"
    assert q.batch_count == 2 and not store.outstanding
    assert all(j.state == "finished" for j in journal.jobs)
    assert dl.partial_path.read_bytes() == dl2.partial_path.read_bytes() == DOWNLOAD_BYTES


def test_shared_volume_batches_remain_sequential(dual, journal, store):
    dl, ex, dc, xc = prepare(dual, journal, store, shared=True)
    q = session(dual, (ex, dl))
    review = q.review_next()
    assert review.job_ids == ("download",)
    q.run_next(review, confirmed=True)
    settle(q)
    assert store.outstanding == (xc,)
    review = q.review_next()
    assert review.job_ids == ("extract",)
    q.run_next(review, confirmed=True)
    settle(q)
    assert q.review_next().status == "complete"
    assert not store.outstanding


def test_batch_limit_does_not_admit_next_jobs(dual, journal, store):
    dl, ex, _, _ = prepare(dual, journal, store)
    dl2, ex2, dc2, xc2 = extra_pair(dual, journal, store)
    q = session(dual, (dl, ex, dl2, ex2), 1)
    q.run_next(q.review_next(), confirmed=True)
    settle(q)
    before = journal.history(), store.history()
    limited = q.review_next()
    assert limited.status == "batch_limit"
    with pytest.raises(ValueError, match="issued ready"):
        q.run_next(limited, confirmed=True)
    assert (journal.history(), store.history()) == before
    assert store.outstanding == (dc2, xc2)


def test_unregistered_fifo_candidate_is_not_bypassed(dual, journal, store):
    dl, ex, _, _ = prepare(dual, journal, store)
    q = session(dual, (ex,))
    before = journal.history(), store.history()
    review = q.review_next()
    assert review.status == "unregistered_candidate"
    with pytest.raises(ValueError):
        q.run_next(review, confirmed=True)
    assert (journal.history(), store.history()) == before


@pytest.mark.parametrize("mode", ["unconfirmed", "forged", "superseded", "stale"])
def test_review_refusal_before_any_start(dual, journal, store, mode):
    dl, ex, _, _ = prepare(dual, journal, store)
    q = session(dual, (dl, ex))
    review = q.review_next()
    if mode == "superseded":
        q.review_next()
    if mode == "stale":
        queue(journal, request("later", B), "extract")
    before = journal.history(), store.history()
    with pytest.raises(PermissionError if mode == "unconfirmed" else ValueError):
        q.run_next(replace(review) if mode == "forged" else review,
                   confirmed=mode != "unconfirmed")
    assert (journal.history(), store.history()) == before
    assert not dl.partial_path.exists()
    if mode == "stale":
        assert q.phase == "review_required"


@pytest.mark.parametrize("mode", ["unconfirmed", "unattested", "stale"])
def test_settlement_is_explicit_and_rechecked(dual, journal, store, mode):
    dl, ex, dc, xc = prepare(dual, journal, store)
    q = session(dual, (dl, ex))
    q.run_next(q.review_next(), confirmed=True)
    preview = q.review_settlement()
    if mode == "stale":
        queue(journal, request("later", B), "extract")
    before = journal.history(), store.history()
    with pytest.raises(ValueError if mode == "stale" else PermissionError):
        q.confirm_settlement(preview, reason="Fixture joined",
                             confirmed=mode != "unconfirmed",
                             writes_stopped=mode != "unattested")
    assert (journal.history(), store.history()) == before
    assert store.outstanding == (dc, xc)


def test_failed_worker_halts_session_and_retains_claims(dual, journal, store, monkeypatch):
    dl, ex, dc, xc = prepare(dual, journal, store)
    original = journal.confirm

    def fail_stop(preview, **kwargs):
        if preview.event.action == "stop" and preview.event.record.kind == "download":
            raise RuntimeError("Fixture stop failed")
        return original(preview, **kwargs)

    monkeypatch.setattr(journal, "confirm", fail_stop)
    q = session(dual, (dl, ex))
    result = q.run_next(q.review_next(), confirmed=True)
    assert result is q.last_batch and q.phase == "review_required"
    assert result.attempts[0].error and result.attempts[1].result.outcome == "completed"
    assert store.outstanding == (dc, xc)
    with pytest.raises(RuntimeError):
        q.review_settlement()
    with pytest.raises(RuntimeError):
        q.review_next()


def test_failed_ack_stops_session_preserving_release_gap(dual, journal, store, monkeypatch):
    dl, ex, dc, xc = prepare(dual, journal, store)
    q = session(dual, (dl, ex))
    q.run_next(q.review_next(), confirmed=True)
    original = journal.confirm

    def fail_ack(preview, **kwargs):
        if preview.event.action == "ack_release":
            raise RuntimeError("Fixture ack failed")
        return original(preview, **kwargs)

    monkeypatch.setattr(journal, "confirm", fail_ack)
    with pytest.raises(RuntimeError, match="Fixture ack failed"):
        settle(q)
    assert q.phase == "review_required"
    assert store.outstanding == (xc,)
    assert all(j.state == "stopped" for j in journal.jobs)
    with pytest.raises(RuntimeError):
        q.review_next()


def test_close_at_settlement_boundary_preserves_all_claims(dual, journal, store):
    dl, ex, dc, xc = prepare(dual, journal, store)
    q = session(dual, (dl, ex))
    q.run_next(q.review_next(), confirmed=True)
    preview = q.review_settlement()
    before = journal.history(), store.history()
    q.close()
    assert q.phase == "closed"
    with pytest.raises(ValueError):
        q.confirm_settlement(preview, reason="Fixture joined",
                             writes_stopped=True, confirmed=True)
    assert (journal.history(), store.history()) == before
    assert store.outstanding == (dc, xc)


def test_pause_invalidates_review_and_requires_explicit_resume(dual, journal, store):
    dl, ex, _, _ = prepare(dual, journal, store)
    q = session(dual, (dl, ex))
    review = q.review_next()
    before = journal.history(), store.history()
    q.request_pause()
    assert q.pause_requested
    with pytest.raises(RuntimeError, match="paused"):
        q.run_next(review, confirmed=True)
    assert q.review_next().status == "paused"
    with pytest.raises(PermissionError):
        q.resume()
    assert (journal.history(), store.history()) == before
    q.resume(confirmed=True)
    assert not q.pause_requested
    with pytest.raises(ValueError, match="issued ready"):
        q.run_next(review, confirmed=True)
    q.run_next(q.review_next(), confirmed=True)
    settle(q)
    assert q.review_next().status == "complete"


def test_pause_while_batch_running_is_nonblocking_and_preserves_settlement(dual, journal, store, monkeypatch):
    dl, ex, _, _ = prepare(dual, journal, store)
    dl2, ex2, dc2, xc2 = extra_pair(dual, journal, store)
    q = session(dual, (dl, ex, dl2, ex2))
    review = q.review_next()
    ready, proceed = Event(), Event()
    original = queue_module.run_reviewed_batch

    def paused_call(*args, **kwargs):
        ready.set()
        if not proceed.wait(20):
            raise RuntimeError("Fixture synchronization timeout")
        return original(*args, **kwargs)

    monkeypatch.setattr(queue_module, "run_reviewed_batch", paused_call)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(q.run_next, review, confirmed=True)
        try:
            assert ready.wait(20)
            q.request_pause()
            assert q.pause_requested
            assert not future.done()
        finally:
            proceed.set()
        assert all(a.result.outcome == "completed" for a in future.result(timeout=30).attempts)
    assert q.phase == "awaiting_settlement"
    with pytest.raises(RuntimeError, match="ready boundary"):
        q.resume(confirmed=True)
    settle(q)
    assert store.outstanding == (dc2, xc2)
    assert q.review_next().status == "paused"
    q.resume(confirmed=True)
    assert q.review_next().job_ids == ("download2", "extract2")


def test_pause_resume_refuses_external_history_change(dual, journal, store):
    dl, ex, _, _ = prepare(dual, journal, store)
    q = session(dual, (dl, ex))
    q.request_pause()
    queue(journal, request("later", B), "extract")
    before = journal.history(), store.history()
    with pytest.raises(ValueError, match="outside this session"):
        q.resume(confirmed=True)
    assert q.phase == "review_required"
    assert (journal.history(), store.history()) == before


def test_new_session_after_completed_boundary_uses_fresh_review(dual, journal, store):
    dl, ex, _, _ = prepare(dual, journal, store)
    dl2, ex2, dc2, xc2 = extra_pair(dual, journal, store)
    q = session(dual, (dl, ex, dl2, ex2), 1)
    q.run_next(q.review_next(), confirmed=True)
    settle(q)
    stale = q.review_next()
    q.close()
    gate = reopen(dual, journal, store)
    fresh_dl = SyntheticTransfer.create_dual(gate, "download2", DOWNLOAD_BYTES, development_mode=True)
    fresh_ex = SyntheticExtraction.create_dual(gate, "extract2", ZIP_BYTES, development_mode=True)
    fresh = session(gate, (fresh_dl, fresh_ex))
    with pytest.raises(ValueError, match="issued ready"):
        fresh.run_next(stale, confirmed=True)
    assert store.outstanding == (dc2, xc2)
    fresh.run_next(fresh.review_next(), confirmed=True)
    settle(fresh)
    assert fresh.review_next().status == "complete"
    assert not store.outstanding


def test_unreserved_fifo_head_reports_reservation_wait(dual, journal, store):
    queue(journal, request("earlier"), "download")
    dl, ex, _, _ = prepare(dual, journal, store)
    q = session(dual, (dl, ex))
    # The independent extraction candidate may proceed, but the later
    # download must never bypass its older unreserved head.
    review = q.review_next()
    assert review.job_ids == ("extract",)
    q.run_next(review, confirmed=True)
    settle(q)
    before = journal.history(), store.history()
    assert q.review_next().status == "awaiting_reservation"
    assert (journal.history(), store.history()) == before
    assert not dl.partial_path.exists()
