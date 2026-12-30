"""Nonblocking single-owner controller using isolated generated-file workers."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event, get_ident
from time import monotonic, sleep

import pytest

from game_archive_manager.library.dual_engine_controller import ReviewedQueueController
from game_archive_manager.library import dual_engine_queue_session as queue_module
from test_dual_engine_lifetime_gate import dual
from test_dual_engine_queue_session import session, extra_pair
from test_dual_engine_synthetic_extraction import prepare
from test_persistent_job_journal import journal, queue
from test_persistent_storage_reservations import store
from test_dual_engine_planner import request
from test_storage_reservation import B


def collect(controller):
    deadline = monotonic() + 30
    while monotonic() < deadline:
        result = controller.poll()
        if result is not None:
            return result
        sleep(.01)
    pytest.fail("Controller fixture command did not finish within bound")


def execute(controller, action, *args, **kwargs):
    getattr(controller, action)(*args, **kwargs)
    result = collect(controller)
    assert result.operation == action and result.error is None, result
    return result.result


def finish(controller):
    preview = execute(controller, "review_settlement")
    return execute(controller, "confirm_settlement", preview,
                   reason="Fixture writers independently joined",
                   writes_stopped=True, confirmed=True)


def make(dual, journal, store):
    dl, ex, dc, xc = prepare(dual, journal, store)
    return ReviewedQueueController(session(dual, (dl, ex)), development_mode=True), dc, xc


def test_control_thread_executes_reviewed_batch_and_explicit_settlement(dual, journal, store, monkeypatch):
    controller, dc, xc = make(dual, journal, store)
    caller = get_ident()
    threads = []
    original = queue_module.run_reviewed_batch

    def record(*args, **kwargs):
        threads.append(get_ident())
        return original(*args, **kwargs)

    monkeypatch.setattr(queue_module, "run_reviewed_batch", record)
    try:
        review = execute(controller, "review_next")
        assert review.job_ids == ("download", "extract")
        batch = execute(controller, "run_next", review, confirmed=True)
        assert threads and threads[0] != caller
        assert all(a.result.outcome == "completed" for a in batch.attempts)
        assert controller.status.phase == "awaiting_settlement"
        assert store.outstanding == (dc, xc)
        finish(controller)
        assert not store.outstanding
        assert execute(controller, "review_next").status == "complete"
    finally:
        execute(controller, "close")
    assert controller.status.closed and controller.poll() is None


def test_busy_controller_never_blocks_or_queues_second_command(dual, journal, store, monkeypatch):
    controller, dc, xc = make(dual, journal, store)
    ready, proceed = Event(), Event()
    original = queue_module.run_reviewed_batch

    def hold(*args, **kwargs):
        ready.set()
        if not proceed.wait(20):
            raise RuntimeError("Fixture barrier expired")
        return original(*args, **kwargs)

    monkeypatch.setattr(queue_module, "run_reviewed_batch", hold)
    review = execute(controller, "review_next")
    controller.run_next(review, confirmed=True)
    try:
        assert ready.wait(10)
        assert controller.poll() is None
        assert controller.status.operation == "run_next"
        with pytest.raises(RuntimeError, match="outstanding"):
            controller.review_next()
        with pytest.raises(RuntimeError, match="outstanding"):
            controller.close()
        controller.request_pause()
        assert controller.status.pause_requested
        assert store.outstanding == (dc, xc)
    finally:
        proceed.set()
    try:
        result = collect(controller)
        assert result.error is None
        assert controller.status.phase == "awaiting_settlement"
        finish(controller)
        execute(controller, "resume", confirmed=True)
    finally:
        execute(controller, "close")


@pytest.mark.parametrize("mode", ["unconfirmed", "forged", "foreign_thread", "pause"])
def test_invalid_review_refused_without_mutation(dual, journal, store, mode):
    controller, _, _ = make(dual, journal, store)
    try:
        review = execute(controller, "review_next")
        before = journal.history(), store.history()
        if mode == "foreign_thread":
            with ThreadPoolExecutor(max_workers=1) as pool:
                with pytest.raises(RuntimeError, match="creating thread"):
                    pool.submit(controller.run_next, review, confirmed=True).result(timeout=5)
        elif mode == "pause":
            controller.request_pause()
            with pytest.raises(ValueError, match="collected ready"):
                controller.run_next(review, confirmed=True)
        else:
            error = PermissionError if mode == "unconfirmed" else ValueError
            with pytest.raises(error):
                controller.run_next(replace(review) if mode == "forged" else review,
                                    confirmed=mode != "unconfirmed")
        assert (journal.history(), store.history()) == before
        assert controller.status.operation is None
    finally:
        execute(controller, "close")


def test_stale_evidence_error_reported_without_automatic_retry(dual, journal, store):
    controller, _, _ = make(dual, journal, store)
    try:
        review = execute(controller, "review_next")
        queue(journal, request("later", B), "extract")
        before = journal.history(), store.history()
        controller.run_next(review, confirmed=True)
        completion = collect(controller)
        assert completion.error.startswith("ValueError:")
        assert completion.result is None
        assert completion.phase == "review_required"
        assert (journal.history(), store.history()) == before
        assert controller.poll() is None
    finally:
        execute(controller, "close")


def test_close_preserves_unsettled_claims_and_disables_commands(dual, journal, store):
    controller, dc, xc = make(dual, journal, store)
    execute(controller, "run_next", execute(controller, "review_next"), confirmed=True)
    preview = execute(controller, "review_settlement")
    before = journal.history(), store.history()
    with pytest.raises(PermissionError):
        controller.confirm_settlement(preview, reason="Not attested", confirmed=True)
    with pytest.raises(ValueError):
        controller.confirm_settlement(replace(preview), reason="Forged",
                                      confirmed=True, writes_stopped=True)
    execute(controller, "close")
    assert controller.status.closed
    assert store.outstanding == (dc, xc)
    assert (journal.history(), store.history()) == before
    with pytest.raises(RuntimeError, match="closed"):
        controller.review_next()


def test_pause_after_first_batch_blocks_second_until_new_review(dual, journal, store):
    dl, ex, _, _ = prepare(dual, journal, store)
    dl2, ex2, dc2, xc2 = extra_pair(dual, journal, store)
    controller = ReviewedQueueController(session(dual, (dl, ex, dl2, ex2)),
                                         development_mode=True)
    try:
        execute(controller, "run_next", execute(controller, "review_next"), confirmed=True)
        controller.request_pause()
        finish(controller)
        assert store.outstanding == (dc2, xc2)
        assert execute(controller, "review_next").status == "paused"
        execute(controller, "resume", confirmed=True)
        review = execute(controller, "review_next")
        assert review.job_ids == ("download2", "extract2")
        execute(controller, "run_next", review, confirmed=True)
        finish(controller)
        assert not store.outstanding
        assert execute(controller, "review_next").status == "complete"
    finally:
        execute(controller, "close")
