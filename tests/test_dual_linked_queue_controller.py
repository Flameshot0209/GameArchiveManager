"""Nonblocking linked controller using only isolated synthetic fixtures."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event, get_ident

import pytest

from game_archive_manager.library.dual_linked_queue_controller import ReviewedLinkedQueueController
from game_archive_manager.library.dual_linked_queue_session import ReviewedLinkedQueueSession
from test_dual_engine_controller import collect, execute
from test_dual_engine_lifetime_gate import dual
from test_dual_linked_queue_session import catalog, session
from test_persistent_job_journal import journal, queue
from test_persistent_storage_reservations import store
from test_dual_engine_planner import request


def make(dual, journal, store, count=1):
    return ReviewedLinkedQueueController(
        session(dual, catalog(dual, journal, store, count)), development_mode=True)


def act(c, stage):
    review = execute(c, "review_next")
    assert review.stage == stage
    return execute(c, "confirm_next", review, confirmed=True)


def settle(c, stage):
    review = execute(c, "review_next")
    assert review.stage == stage
    return execute(c, "confirm_settlement", review, reason="Independent fixture review",
                   writes_stopped=True, confirmed=True)


def test_two_pairs_explicitly_processed_on_control_thread(dual, journal, store, monkeypatch):
    c = make(dual, journal, store, 2)
    caller, threads = get_ident(), []
    original = ReviewedLinkedQueueSession.confirm_next

    def record(self, *args, **kwargs):
        threads.append(get_ident())
        return original(self, *args, **kwargs)

    monkeypatch.setattr(ReviewedLinkedQueueSession, "confirm_next", record)
    try:
        for index in range(2):
            assert act(c, "download_ready").stage == "publication_required"
            assert len(store.outstanding) == 4 - 2 * index
            assert act(c, "publication_required").status == "validated_final"
            settle(c, "download_settlement_required")
            assert act(c, "extraction_ready").outcome == "completed"
            settle(c, "extraction_settlement_required")
            assert c.status.completed_pairs == index + 1
        assert execute(c, "review_next").stage == "complete"
        assert not store.outstanding
        assert len(threads) == 6 and len(set(threads)) == 1 and threads[0] != caller
    finally:
        execute(c, "close")


@pytest.mark.parametrize("mode", ["forged", "unconfirmed", "foreign", "superseded", "wrong_operation", "pause"])
def test_invalid_collected_review_never_mutates(dual, journal, store, mode):
    c = make(dual, journal, store)
    try:
        review = execute(c, "review_next")
        before = journal.history(), store.history()
        if mode == "foreign":
            with ThreadPoolExecutor(max_workers=1) as pool:
                with pytest.raises(RuntimeError, match="creating thread"):
                    pool.submit(c.confirm_next, review, confirmed=True).result(timeout=5)
        elif mode == "wrong_operation":
            with pytest.raises(ValueError):
                c.confirm_settlement(review, reason="Fixture", writes_stopped=True, confirmed=True)
        else:
            if mode == "superseded":
                execute(c, "review_next")
            if mode == "pause":
                c.request_pause()
            with pytest.raises(PermissionError if mode == "unconfirmed" else ValueError):
                c.confirm_next(replace(review) if mode == "forged" else review,
                               confirmed=mode != "unconfirmed")
        assert c.status.operation is None
        assert (journal.history(), store.history()) == before
    finally:
        execute(c, "close")


def test_pause_during_inflight_review_invalidates_returned_dispatch(dual, journal, store, monkeypatch):
    c = make(dual, journal, store)
    ready, proceed = Event(), Event()
    original = ReviewedLinkedQueueSession.review_next

    def hold(self):
        review = original(self)
        ready.set()
        if not proceed.wait(20):
            raise RuntimeError("Fixture barrier expired")
        return review

    with monkeypatch.context() as patch:
        patch.setattr(ReviewedLinkedQueueSession, "review_next", hold)
        c.review_next()
        try:
            assert ready.wait(10)
            assert c.poll() is None
            with pytest.raises(RuntimeError, match="outstanding"):
                c.review_next()
            with pytest.raises(RuntimeError, match="outstanding"):
                c.close()
            c.request_pause()
            assert c.status.pause_requested
        finally:
            proceed.set()
        completion = collect(c)
    try:
        assert completion.error is None and completion.result.stage == "download_ready"
        with pytest.raises(ValueError):
            c.confirm_next(completion.result, confirmed=True)
        assert execute(c, "review_next").stage == "paused"
        execute(c, "resume", confirmed=True)
        assert act(c, "download_ready").stage == "publication_required"
    finally:
        execute(c, "close")


def test_pause_preserves_separately_attested_settlement(dual, journal, store):
    c = make(dual, journal, store)
    try:
        act(c, "download_ready")
        act(c, "publication_required")
        review = execute(c, "review_next")
        c.request_pause()
        before = journal.history(), store.history()
        with pytest.raises(PermissionError):
            c.confirm_settlement(review, reason="Fixture", confirmed=True)
        with pytest.raises(ValueError):
            c.confirm_settlement(replace(review), reason="Fixture", writes_stopped=True, confirmed=True)
        assert (journal.history(), store.history()) == before
        execute(c, "confirm_settlement", review, reason="Independent fixture review",
                writes_stopped=True, confirmed=True)
        assert len(store.outstanding) == 1
        assert execute(c, "review_next").stage == "paused"
        execute(c, "resume", confirmed=True)
        act(c, "extraction_ready")
        settle(c, "extraction_settlement_required")
        assert c.status.completed_pairs == 1
    finally:
        execute(c, "close")


def test_history_change_halts_without_retry_or_release(dual, journal, store):
    c = make(dual, journal, store)
    try:
        review = execute(c, "review_next")
        queue(journal, request("unexpected"), "download")
        before = journal.history(), store.history()
        c.confirm_next(review, confirmed=True)
        result = collect(c)
        assert result.error.startswith("ValueError:")
        assert result.stage == "review_required" and result.result is None
        assert result.last_session_result is None
        assert (journal.history(), store.history()) == before
        assert c.poll() is None
    finally:
        execute(c, "close")


def test_ack_gap_reported_without_retry_and_prior_result_retained(dual, journal, store, monkeypatch):
    c = make(dual, journal, store)
    try:
        act(c, "download_ready")
        publication = act(c, "publication_required")
        review = execute(c, "review_next")
        before = journal.history(), store.history()
        original = journal.confirm

        def refuse(preview, **kwargs):
            if preview.event.action == "ack_release":
                raise RuntimeError("Fixture acknowledgement failed")
            return original(preview, **kwargs)

        monkeypatch.setattr(journal, "confirm", refuse)
        c.confirm_settlement(review, reason="Fixture", writes_stopped=True, confirmed=True)
        completion = collect(c)
        assert completion.error.startswith("RuntimeError:")
        assert completion.stage == "review_required" and completion.result is None
        assert completion.last_session_result is publication
        assert journal.history() == before[0]
        assert len(store.history()) == len(before[1]) + 1
        assert len(store.outstanding) == 1
        assert c.poll() is None
    finally:
        execute(c, "close")


def test_close_preserves_claims_and_requires_opt_in(dual, journal, store):
    s = session(dual, catalog(dual, journal, store, 1))
    with pytest.raises(PermissionError):
        ReviewedLinkedQueueController(s)
    c = ReviewedLinkedQueueController(s, development_mode=True)
    act(c, "download_ready")
    before = journal.history(), store.history()
    execute(c, "close")
    assert c.status.closed and c.status.stage == "closed"
    assert len(store.outstanding) == 2
    assert (journal.history(), store.history()) == before
    assert c.poll() is None
    with pytest.raises(RuntimeError, match="closed"):
        c.review_next()


def test_pause_during_dispatch_keeps_completed_result_and_requires_fresh_review(dual, journal, store, monkeypatch):
    c = make(dual, journal, store)
    ready, proceed = Event(), Event()
    original = ReviewedLinkedQueueSession.confirm_next

    def hold(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        ready.set()
        if not proceed.wait(20):
            raise RuntimeError("Fixture barrier expired")
        return result

    try:
        review = execute(c, "review_next")
        with monkeypatch.context() as patch:
            patch.setattr(ReviewedLinkedQueueSession, "confirm_next", hold)
            c.confirm_next(review, confirmed=True)
            try:
                assert ready.wait(10)
                assert c.poll() is None
                assert c.status.operation == "confirm_next"
                c.request_pause()
                assert c.status.pause_requested
                with pytest.raises(RuntimeError, match="outstanding"):
                    c.resume(confirmed=True)
                with pytest.raises(RuntimeError, match="outstanding"):
                    c.close()
            finally:
                proceed.set()
            completion = collect(c)
        assert completion.error is None
        assert completion.result.stage == "publication_required"
        assert completion.last_session_result is completion.result
        before = journal.history(), store.history()
        assert execute(c, "review_next").stage == "paused"
        assert (journal.history(), store.history()) == before
        assert len(store.outstanding) == 2
        execute(c, "resume", confirmed=True)
        assert act(c, "publication_required").status == "validated_final"
    finally:
        execute(c, "close")


def test_pause_during_settlement_review_preserves_separate_confirmation(dual, journal, store, monkeypatch):
    c = make(dual, journal, store)
    try:
        act(c, "download_ready")
        act(c, "publication_required")
        ready, proceed = Event(), Event()
        original = ReviewedLinkedQueueSession.review_next

        def hold(self):
            review = original(self)
            ready.set()
            if not proceed.wait(20):
                raise RuntimeError("Fixture barrier expired")
            return review

        before = journal.history(), store.history()
        with monkeypatch.context() as patch:
            patch.setattr(ReviewedLinkedQueueSession, "review_next", hold)
            c.review_next()
            try:
                assert ready.wait(10)
                c.request_pause()
                assert c.status.pause_requested and c.poll() is None
            finally:
                proceed.set()
            completion = collect(c)
        assert completion.error is None
        review = completion.result
        assert review.stage == "download_settlement_required"
        assert (journal.history(), store.history()) == before
        with pytest.raises(PermissionError):
            c.confirm_settlement(review, reason="Unattested", confirmed=True)
        execute(c, "confirm_settlement", review, reason="Independent fixture review",
                writes_stopped=True, confirmed=True)
        assert len(store.outstanding) == 1
        assert execute(c, "review_next").stage == "paused"
    finally:
        execute(c, "close")


def test_post_transfer_history_error_exposes_actual_retained_result(dual, journal, store, monkeypatch):
    from game_archive_manager.library.dual_linked_download_run import ReviewedLinkedDownloadRun

    c = make(dual, journal, store)
    original = ReviewedLinkedDownloadRun.confirm

    def append_after_transfer(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        assert result.stage == "publication_required"
        queue(journal, request("unrelated-after-transfer"), "download")
        return result

    try:
        review = execute(c, "review_next")
        before = journal.history(), store.history()
        monkeypatch.setattr(ReviewedLinkedDownloadRun, "confirm", append_after_transfer)
        c.confirm_next(review, confirmed=True)
        result = collect(c)
        assert result.error.startswith("ValueError:")
        assert result.stage == "review_required" and result.result is None
        assert result.last_session_result.stage == "publication_required"
        assert result.last_session_result.transfer.outcome == "completed"
        assert len(journal.history()) == len(before[0]) + 3
        assert store.history() == before[1] and len(store.outstanding) == 2
        assert c.poll() is None
    finally:
        execute(c, "close")
