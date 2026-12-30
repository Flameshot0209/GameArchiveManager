"""Explicit post-join settlement with disposable generated-file batches."""
from dataclasses import replace

import pytest

from game_archive_manager.library.cooperative_worker_gate import WorkerBusyError
from game_archive_manager.library.dual_engine_batch import run_reviewed_batch
from game_archive_manager.library.dual_engine_settlement import ReviewedBatchSettlement
from test_dual_engine_lifetime_gate import dual
from test_dual_engine_planner import plan, request
from test_dual_engine_synthetic_extraction import prepare, DOWNLOAD_BYTES
from test_persistent_job_journal import journal, queue
from test_persistent_storage_reservations import store
from test_storage_reservation import B


def joined(dual, journal, store, first="download"):
    dl, ex, dc, xc = prepare(dual, journal, store, first=first)
    workers = (dl, ex) if first == "download" else (ex, dl)
    result = run_reviewed_batch(dual, plan(journal), workers,
                                development_mode=True, confirmed=True, chunk_size=5)
    assert all(a.result is not None and a.result.outcome == "completed"
               for a in result.attempts), result
    return result, dl, dc, xc


def confirm(service, preview, **kwargs):
    options = dict(reason="Fixture workers independently joined",
                   writes_stopped=True, confirmed=True)
    options.update(kwargs)
    return service.confirm(preview, **options)


@pytest.mark.parametrize("first", ["download", "extract"])
def test_explicit_settlement_of_both_joined_workers(dual, journal, store, first):
    batch, dl, dc, xc = joined(dual, journal, store, first)
    service = ReviewedBatchSettlement(dual, development_mode=True)
    before = journal.history(), store.history()
    preview = service.preview(batch, ("download", "extract"))
    assert len(preview.items) == 2
    assert (journal.history(), store.history()) == before
    assert all(item.release_pending for item in preview.items)
    result = confirm(service, preview)
    assert len(result.releases) == len(result.acknowledgements) == 2
    assert not store.outstanding
    assert all(j.state == "finished" and j.outcome == "completed" for j in journal.jobs)
    assert dl.partial_path.read_bytes() == DOWNLOAD_BYTES
    assert len(store.history()) == len(before[1]) + 2
    with pytest.raises(ValueError, match="issued"):
        confirm(service, preview)


@pytest.mark.parametrize("mode", ["unconfirmed", "unattested", "forged", "stale", "busy"])
def test_refusal_does_not_partially_settle(dual, journal, store, mode):
    batch, _, dc, xc = joined(dual, journal, store)
    service = ReviewedBatchSettlement(dual, development_mode=True)
    preview = service.preview(batch, ("download", "extract"))
    if mode == "stale":
        queue(journal, request("later", B), "extract")
    before = journal.history(), store.history()
    if mode == "busy":
        with dual.hold_engine("extract"):
            with pytest.raises(WorkerBusyError):
                confirm(service, preview)
    else:
        error = PermissionError if mode in ("unconfirmed", "unattested") else ValueError
        with pytest.raises(error):
            confirm(service, replace(preview) if mode == "forged" else preview,
                    confirmed=mode != "unconfirmed", writes_stopped=mode != "unattested")
    assert (journal.history(), store.history()) == before
    assert store.outstanding == (dc, xc)


def test_single_selection_does_not_release_other_job(dual, journal, store):
    batch, _, dc, xc = joined(dual, journal, store)
    service = ReviewedBatchSettlement(dual, development_mode=True)
    confirm(service, service.preview(batch, ("extract",)))
    assert store.outstanding == (dc,)
    assert {j.demand.job_id: j.state for j in journal.jobs} == {
        "download": "stopped", "extract": "finished"}
    confirm(service, service.preview(batch, ("download",)))
    assert not store.outstanding


def test_release_ack_failure_retains_exact_gap_for_new_review(dual, journal, store, monkeypatch):
    batch, _, dc, xc = joined(dual, journal, store)
    service = ReviewedBatchSettlement(dual, development_mode=True)
    original = journal.confirm

    def fail_ack(preview, **kwargs):
        if preview.event.action == "ack_release":
            raise RuntimeError("Fixture acknowledgement failed")
        return original(preview, **kwargs)

    preview = service.preview(batch, ("download", "extract"))
    with monkeypatch.context() as patch:
        patch.setattr(journal, "confirm", fail_ack)
        with pytest.raises(RuntimeError, match="acknowledgement failed"):
            confirm(service, preview)
    assert store.outstanding == (xc,)
    assert all(j.state == "stopped" for j in journal.jobs)
    before = len(store.history())
    retry = service.preview(batch, ("download", "extract"))
    assert [item.release_pending for item in retry.items] == [False, True]
    result = confirm(service, retry)
    assert len(result.releases) == 1 and len(result.acknowledgements) == 2
    assert len(store.history()) == before + 1
    assert not store.outstanding


def test_started_worker_without_stop_is_not_settled(dual, journal, store, monkeypatch):
    dl, ex, dc, xc = prepare(dual, journal, store)
    original = journal.confirm

    def fail_stop(preview, **kwargs):
        if preview.event.action == "stop" and preview.event.record.kind == "download":
            raise RuntimeError("Fixture stop failed")
        return original(preview, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(journal, "confirm", fail_stop)
        batch = run_reviewed_batch(dual, plan(journal), (dl, ex),
                                    development_mode=True, confirmed=True)
    service = ReviewedBatchSettlement(dual, development_mode=True)
    before = journal.history(), store.history()
    with pytest.raises(ValueError, match="no returned stopped outcome"):
        service.preview(batch, ("download", "extract"))
    assert (journal.history(), store.history()) == before
    confirm(service, service.preview(batch, ("extract",)))
    assert store.outstanding == (dc,)
    assert {j.demand.job_id: j.state for j in journal.jobs} == {
        "download": "started", "extract": "finished"}


def test_forged_outcome_or_wrong_selection_refused(dual, journal, store):
    batch, _, dc, xc = joined(dual, journal, store)
    service = ReviewedBatchSettlement(dual, development_mode=True)
    before = journal.history(), store.history()
    first = batch.attempts[0]
    forged = replace(batch, attempts=(replace(first, result=replace(first.result,
                     outcome="failed")), batch.attempts[1]))
    with pytest.raises(ValueError, match="durable stopped outcome"):
        service.preview(forged, ("download",))
    for selected in ((), ("missing",), ("download", "download")):
        with pytest.raises(ValueError):
            service.preview(batch, selected)
    assert (journal.history(), store.history()) == before
