"""Bounded reviewed transfer/publication; synthetic fixtures only."""
from dataclasses import replace

import pytest

from game_archive_manager.library.dual_linked_download_run import ReviewedLinkedDownloadRun
from game_archive_manager.library.dual_linked_queue_handoff import ReviewedLinkedQueueHandoff
from game_archive_manager.library.dual_synthetic_finalization import DualSyntheticFinalizer
from game_archive_manager.library.synthetic_transfer import SyntheticTransfer
from game_archive_manager.library.storage_reservation import ByteBudget, StorageDemand
from test_dual_engine_lifetime_gate import dual
from test_dual_engine_planner import request, reserve
from test_dual_linked_queue_handoff import explicit_settle
from test_persistent_job_journal import journal, queue, transition
from test_persistent_storage_reservations import store, admit
from test_storage_reservation import A, B, SA, SB, Provider
from test_synthetic_extraction import PAYLOAD


def prepared(dual, journal, store, *, max_actions=2, older=False, wrong_volume=False,
             output_budget=None, extract_budget=10, payload=PAYLOAD):
    if older:
        reserve(journal, store, request("older"), "download", (SA,))
    demand = StorageDemand("download", ByteBudget(A, len(payload)),
                           ByteBudget(A, len(payload) if output_budget is None else output_budget),
                           ByteBudget(A, 0))
    queue(journal, demand, "download")
    dc = admit(store, demand, scopes=(SA,), provider=Provider(10000, 10000)).decision.reservation
    assert dc is not None
    transition(journal, "bind", job="download", reservation_id=dc.reservation_id)
    demand = StorageDemand("extract", ByteBudget(B if wrong_volume else A, 0),
                           ByteBudget(B, extract_budget), ByteBudget(B, 10))
    xc = reserve(journal, store, demand, "extract", (SB,))
    worker = SyntheticTransfer.create_dual(dual, "download", payload, development_mode=True)
    run = ReviewedLinkedDownloadRun(dual, worker, "extract", max_actions=max_actions,
                                    chunk_size=64, development_mode=True)
    return worker, run, dc, xc


def finalizer(dual, worker, result):
    return DualSyntheticFinalizer(dual, result.descriptor, result.transfer.ownership,
                                 worker._payload, development_mode=True)


def test_two_actions_stop_before_settlement_and_linked_handoff(dual, journal, store):
    worker, run, dc, xc = prepared(dual, journal, store)
    before = journal.history(), store.history()
    review = run.review()
    assert (journal.history(), store.history()) == before
    assert not worker.partial_path.exists()
    result = run.confirm(review, confirmed=True)
    assert result.stage == "download_settlement_required", result.error
    assert result.transfer.outcome == "completed"
    assert result.publication.status == "validated_final"
    assert store.outstanding == (dc, xc)
    assert len(journal.history()) == len(before[0]) + 2
    assert store.history() == before[1]
    f = finalizer(dual, worker, result)
    assert f.target_path.read_bytes() == worker.partial_path.read_bytes() == PAYLOAD
    handoff = ReviewedLinkedQueueHandoff(f, "extract", development_mode=True)
    assert handoff.review_next().stage == "download_settlement_required"
    with pytest.raises(ValueError):
        run.confirm(review, confirmed=True)
    explicit_settle(dual, journal, "download", result.transfer.ownership)
    next_review = handoff.review_next()
    assert next_review.stage == "extraction_ready"
    extraction = handoff.confirm_next(next_review, confirmed=True)
    assert extraction.outcome == "completed", extraction.error
    assert (extraction.folder / "first.bin").read_bytes() == b"abc"
    assert store.outstanding == (xc,)


def test_one_action_bound_preserves_completed_transfer(dual, journal, store):
    worker, run, dc, xc = prepared(dual, journal, store, max_actions=1)
    result = run.confirm(run.review(), confirmed=True)
    assert result.stage == "publication_required", result.error
    f = finalizer(dual, worker, result)
    assert not f._artifacts() and store.outstanding == (dc, xc)
    handoff = ReviewedLinkedQueueHandoff(f, "extract", development_mode=True)
    assert handoff.review_next().stage == "publication_required"
    assert worker.partial_path.read_bytes() == PAYLOAD


@pytest.mark.parametrize("mode", ["unconfirmed", "forged", "superseded", "paused"])
def test_exact_review_and_confirmation_required(dual, journal, store, mode):
    worker, run, dc, xc = prepared(dual, journal, store)
    review = run.review()
    if mode == "superseded":
        run.review()
    if mode == "paused":
        run.request_pause()
    before = journal.history(), store.history()
    with pytest.raises(PermissionError if mode == "unconfirmed" else
                       RuntimeError if mode == "paused" else ValueError):
        run.confirm(replace(review) if mode == "forged" else review,
                    confirmed=mode != "unconfirmed")
    assert not worker.partial_path.exists()
    assert (journal.history(), store.history()) == before
    assert store.outstanding == (dc, xc)


@pytest.mark.parametrize("mode", ["stale", "busy", "artifact"])
def test_changed_or_busy_before_dispatch_retains_claim(dual, journal, store, mode):
    worker, run, dc, xc = prepared(dual, journal, store)
    review = run.review()
    if mode == "stale":
        queue(journal, request("later"), "download")
    if mode == "artifact":
        worker.partial_path.write_bytes(b"competing")
    before = journal.history(), store.history()
    if mode == "busy":
        with dual.hold_engine("extract"):
            result = run.confirm(review, confirmed=True)
    else:
        result = run.confirm(review, confirmed=True)
    assert result.stage == "review_required" and result.transfer is None
    assert (journal.history(), store.history()) == before
    assert store.outstanding == (dc, xc)
    if mode == "artifact":
        assert worker.partial_path.read_bytes() == b"competing"
    else:
        assert not worker.partial_path.exists()


@pytest.mark.parametrize("options", [{"older": True}, {"wrong_volume": True},
                                     {"output_budget": 1}, {"extract_budget": 1},
                                     {"payload": b"not a zip"}])
def test_invalid_catalog_or_budget_refused_before_admission(dual, journal, store, options):
    worker, run, _, _ = prepared(dual, journal, store, **options)
    before = journal.history(), store.history()
    with pytest.raises(ValueError):
        run.review()
    assert (journal.history(), store.history()) == before
    assert not worker.partial_path.exists()


@pytest.mark.parametrize("mode", ["pause", "extra_history", "tamper"])
def test_intervening_evidence_stops_publication(dual, journal, store, monkeypatch, mode):
    worker, run, dc, xc = prepared(dual, journal, store)
    original = SyntheticTransfer.run_dual

    def changed(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        assert result.outcome == "completed"
        if mode == "pause":
            run.request_pause()
        elif mode == "extra_history":
            queue(journal, request("later"), "download")
        else:
            self.partial_path.write_bytes(b"x" * len(PAYLOAD))
        return result

    monkeypatch.setattr(SyntheticTransfer, "run_dual", changed)
    result = run.confirm(run.review(), confirmed=True)
    assert result.stage == ("publication_required" if mode == "pause" else "review_required")
    assert result.transfer.outcome == "completed"
    f = finalizer(dual, worker, result)
    assert not f._artifacts()
    assert store.outstanding == (dc, xc)


def test_publication_failure_preserves_joined_transfer(dual, journal, store, monkeypatch):
    worker, run, dc, xc = prepared(dual, journal, store)
    original = DualSyntheticFinalizer.confirm

    def fail(self, preview, **kwargs):
        self.target_path.write_bytes(b"competing")
        return original(self, preview, **kwargs)

    monkeypatch.setattr(DualSyntheticFinalizer, "confirm", fail)
    result = run.confirm(run.review(), confirmed=True)
    assert result.stage == "review_required" and result.transfer.outcome == "completed"
    f = finalizer(dual, worker, result)
    assert f.target_path.read_bytes() == b"competing"
    assert worker.partial_path.read_bytes() == PAYLOAD
    assert store.outstanding == (dc, xc)


def test_explicit_opt_in_and_action_bound(dual, journal, store):
    worker, _, _, _ = prepared(dual, journal, store)
    with pytest.raises(PermissionError):
        ReviewedLinkedDownloadRun(dual, worker, "extract", max_actions=2)
    for value in (0, 3, True):
        with pytest.raises(ValueError):
            ReviewedLinkedDownloadRun(dual, worker, "extract", max_actions=value,
                                      development_mode=True)


@pytest.mark.parametrize("mode", ["cancelled", "failed"])
def test_actual_noncompleted_transfer_never_dispatches_publication(dual, journal, store, monkeypatch, mode):
    worker, run, dc, xc = prepared(dual, journal, store)
    original = SyntheticTransfer.run_dual

    def progress(p):
        if mode == "failed" and p.bytes_written >= 64:
            raise RuntimeError("Fixture writer fault")

    def interrupted(self, *args, **kwargs):
        return original(self, *args, **kwargs, on_progress=progress,
                        should_cancel=lambda p: mode == "cancelled" and p.bytes_written >= 64)

    monkeypatch.setattr(SyntheticTransfer, "run_dual", interrupted)
    before = journal.history(), store.history()
    result = run.confirm(run.review(), confirmed=True)
    assert result.stage == "review_required"
    assert result.transfer.outcome == mode
    assert result.publication is None
    assert worker.partial_path.read_bytes() == PAYLOAD[:64]
    assert len(journal.history()) == len(before[0]) + 2
    assert journal.history()[-1].record.outcome == mode
    assert store.history() == before[1]
    assert store.outstanding == (dc, xc)
    assert not finalizer(dual, worker, result)._artifacts()


def test_post_publication_history_change_preserves_both_returned_results(dual, journal, store, monkeypatch):
    worker, run, dc, xc = prepared(dual, journal, store)
    original = DualSyntheticFinalizer.confirm

    def changed(self, preview, **kwargs):
        publication = original(self, preview, **kwargs)
        queue(journal, request("later"), "download")
        return publication

    monkeypatch.setattr(DualSyntheticFinalizer, "confirm", changed)
    result = run.confirm(run.review(), confirmed=True)
    assert result.stage == "review_required"
    assert result.transfer.outcome == "completed"
    assert result.publication.status == "validated_final"
    f = finalizer(dual, worker, result)
    assert f.target_path.read_bytes() == worker.partial_path.read_bytes() == PAYLOAD
    assert store.outstanding == (dc, xc)
    assert journal.history()[-1].record.demand.job_id == "later"
