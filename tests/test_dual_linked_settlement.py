"""Verified linked settlement and durable release gaps, synthetic fixtures."""
from dataclasses import replace

import pytest

from game_archive_manager.library.dual_linked_settlement import ReviewedLinkedSettlement
from game_archive_manager.library.dual_synthetic_finalization import DualSyntheticFinalizer
from game_archive_manager.library.cooperative_worker_gate import WorkerBusyError
from test_dual_engine_lifetime_gate import dual, reopen
from test_dual_engine_planner import request
from test_dual_linked_queue_handoff import prepared
from test_persistent_job_journal import journal, queue
from test_persistent_storage_reservations import store


def confirm(service, preview, **kwargs):
    return service.confirm(preview, reason="Independent fixture stopped-write review",
                           **{"writes_stopped": True, "confirmed": True, **kwargs})


def published(dual, journal, store):
    worker, f, handoff, dc, xc = prepared(dual, journal, store)
    handoff.confirm_next(handoff.review_next(), confirmed=True)
    return worker, f, handoff, dc, xc


def test_linked_settlement_at_both_boundaries(dual, journal, store):
    worker, f, handoff, dc, xc = published(dual, journal, store)
    service = ReviewedLinkedSettlement(f, "extract", development_mode=True)
    before = journal.history(), store.history()
    p = service.preview()
    assert p.item.kind == "download" and p.item.release_pending
    assert p.item.ownership == f._owner
    assert (journal.history(), store.history()) == before
    result = confirm(service, p)
    assert result.items == (p.item,)
    assert len(result.releases) == len(result.acknowledgements) == 1
    assert store.outstanding == (xc,)
    assert journal.history() == (*before[0], result.acknowledgements[0].saved)
    assert store.history() == (*before[1], result.releases[0].saved)
    with pytest.raises(ValueError):
        confirm(service, p)
    r = handoff.confirm_next(handoff.review_next(), confirmed=True)
    assert r.outcome == "completed", r.error
    assert store.outstanding == (xc,)
    p = service.preview()
    assert p.item.kind == "extract" and p.item.ownership == r.ownership
    result = confirm(service, p)
    assert len(result.releases) == len(result.acknowledgements) == 1
    assert not store.outstanding
    assert handoff.review_next().stage == "complete"
    assert worker.partial_path.read_bytes() == f.target_path.read_bytes()
    assert (r.folder / "first.bin").read_bytes() == b"abc"
    with pytest.raises(ValueError):
        service.preview()


@pytest.mark.parametrize("mode", ["unconfirmed", "unattested", "forged", "stale", "superseded",
                                  "busy_download", "busy_extract", "changed_source"])
def test_download_settlement_refusals_are_read_only(dual, journal, store, mode):
    _, f, _, dc, xc = published(dual, journal, store)
    service = ReviewedLinkedSettlement(f, "extract", development_mode=True)
    p = service.preview()
    if mode == "stale":
        queue(journal, request("later"), "download")
    elif mode == "superseded":
        service.preview()
    elif mode == "changed_source":
        data = f.target_path.read_bytes()
        f.target_path.write_bytes(b"x" * len(data))
    before = journal.history(), store.history()
    if mode.startswith("busy_"):
        with dual.hold_engine(mode.removeprefix("busy_")):
            with pytest.raises(WorkerBusyError):
                confirm(service, p)
    else:
        error = PermissionError if mode in ("unconfirmed", "unattested") else ValueError
        with pytest.raises(error):
            confirm(service, replace(p) if mode == "forged" else p,
                    confirmed=mode != "unconfirmed", writes_stopped=mode != "unattested")
    assert (journal.history(), store.history()) == before
    assert store.outstanding == (dc, xc)


def test_unpublished_download_cannot_settle(dual, journal, store):
    _, f, _, dc, xc = prepared(dual, journal, store)
    service = ReviewedLinkedSettlement(f, "extract", development_mode=True)
    before = journal.history(), store.history()
    with pytest.raises(ValueError):
        service.preview()
    assert store.outstanding == (dc, xc)
    assert (journal.history(), store.history()) == before


@pytest.mark.parametrize("mode", ["member", "source"])
def test_extraction_integrity_change_prevents_release(dual, journal, store, mode):
    _, f, handoff, _, xc = published(dual, journal, store)
    service = ReviewedLinkedSettlement(f, "extract", development_mode=True)
    confirm(service, service.preview())
    r = handoff.confirm_next(handoff.review_next(), confirmed=True)
    assert r.outcome == "completed"
    p = service.preview()
    if mode == "member":
        (r.folder / "first.bin").write_bytes(b"xxx")
    else:
        f.target_path.write_bytes(b"x" * len(f.target_path.read_bytes()))
    before = journal.history(), store.history()
    with pytest.raises(ValueError):
        confirm(service, p)
    assert (journal.history(), store.history()) == before
    assert store.outstanding == (xc,)


@pytest.mark.parametrize("kind", ["download", "extract"])
def test_release_ack_gap_requires_fresh_attested_review_after_reopening(dual, journal, store, monkeypatch, kind):
    worker, f, handoff, dc, xc = published(dual, journal, store)
    service = ReviewedLinkedSettlement(f, "extract", development_mode=True)
    if kind == "extract":
        confirm(service, service.preview())
        r = handoff.confirm_next(handoff.review_next(), confirmed=True)
        assert r.outcome == "completed"
    p = service.preview()
    assert p.item.kind == kind
    original = journal.confirm

    def fail_ack(preview, **kwargs):
        if preview.event.action == "ack_release":
            raise RuntimeError("Fixture acknowledgement failed")
        return original(preview, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(journal, "confirm", fail_ack)
        with pytest.raises(RuntimeError, match="acknowledgement failed"):
            confirm(service, p)
    assert store.outstanding == ((xc,) if kind == "download" else ())
    assert next(j for j in journal.jobs if j.demand.job_id == p.item.ownership.job_id).state == "stopped"
    with pytest.raises(ValueError):
        confirm(service, p)
    before = journal.history(), store.history()
    opened = reopen(dual, journal, store)
    restored = DualSyntheticFinalizer(opened, worker.dual_descriptor, f._owner,
                                      worker._payload, development_mode=True)
    service = ReviewedLinkedSettlement(restored, "extract", development_mode=True)
    retry = service.preview()
    assert retry.item.ownership == p.item.ownership
    assert not retry.item.release_pending
    with pytest.raises(PermissionError):
        confirm(service, retry, writes_stopped=False)
    assert (journal.history(), store.history()) == before
    result = confirm(service, retry)
    assert not result.releases and len(result.acknowledgements) == 1
    assert store.history() == before[1]
    assert journal.history() == (*before[0], result.acknowledgements[0].saved)


def test_explicit_opt_in(dual, journal, store):
    _, f, _, _, _ = prepared(dual, journal, store)
    with pytest.raises(PermissionError):
        ReviewedLinkedSettlement(f, "extract")


@pytest.mark.parametrize("kind", ["download", "extract"])
def test_integrity_change_after_release_preserves_gap_without_ack(dual, journal, store, monkeypatch, kind):
    worker, f, handoff, dc, xc = published(dual, journal, store)
    service = ReviewedLinkedSettlement(f, "extract", development_mode=True)
    target = f.target_path
    if kind == "extract":
        confirm(service, service.preview())
        r = handoff.confirm_next(handoff.review_next(), confirmed=True)
        assert r.outcome == "completed"
        target = r.folder / "first.bin"
    original_bytes = target.read_bytes()
    preview = service.preview()
    before = journal.history(), store.history()
    original = store.confirm_release

    def release_then_tamper(*args, **kwargs):
        released = original(*args, **kwargs)
        target.write_bytes(b"x" * len(original_bytes))
        return released

    with monkeypatch.context() as patch:
        patch.setattr(store, "confirm_release", release_then_tamper)
        with pytest.raises(ValueError):
            confirm(service, preview)
    assert journal.history() == before[0]
    assert len(store.history()) == len(before[1]) + 1
    assert store.outstanding == ((xc,) if kind == "download" else ())
    assert target.read_bytes() == b"x" * len(original_bytes)
    with pytest.raises(ValueError):
        service.preview()
    assert journal.history() == before[0]
    assert len(store.history()) == len(before[1]) + 1
    # Restore the exact fixture bytes in place solely to test fresh review.
    target.write_bytes(original_bytes)
    recovered = service.preview()
    assert recovered.item.ownership == preview.item.ownership
    assert not recovered.item.release_pending
    result = confirm(service, recovered)
    assert not result.releases and len(result.acknowledgements) == 1
    assert len(store.history()) == len(before[1]) + 1


def test_history_change_after_release_prevents_acknowledgement(dual, journal, store, monkeypatch):
    _, f, _, dc, xc = published(dual, journal, store)
    service = ReviewedLinkedSettlement(f, "extract", development_mode=True)
    preview = service.preview()
    before = journal.history(), store.history()
    original = store.confirm_release

    def release_then_append(*args, **kwargs):
        released = original(*args, **kwargs)
        queue(journal, request("later"), "download")
        return released

    with monkeypatch.context() as patch:
        patch.setattr(store, "confirm_release", release_then_append)
        with pytest.raises(ValueError):
            confirm(service, preview)
    assert journal.history()[:-1] == before[0]
    assert journal.history()[-1].record.demand.job_id == "later"
    assert len(store.history()) == len(before[1]) + 1
    assert store.outstanding == (xc,)
    recovered = service.preview()
    assert not recovered.item.release_pending
    result = confirm(service, recovered)
    assert not result.releases and len(result.acknowledgements) == 1
    assert len(store.history()) == len(before[1]) + 1
