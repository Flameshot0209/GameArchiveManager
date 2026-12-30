"""Explicit queue handoff stage boundaries; disposable generated ZIP fixtures."""
from dataclasses import replace

import pytest

from game_archive_manager.library.dual_linked_queue_handoff import ReviewedLinkedQueueHandoff
from game_archive_manager.library.dual_synthetic_finalization import DualSyntheticFinalizer
from game_archive_manager.library.synthetic_transfer import SyntheticTransfer
from game_archive_manager.library.cooperative_worker_gate import WorkerBusyError
from game_archive_manager.library.storage_reservation import ByteBudget, StorageDemand
from test_dual_engine_lifetime_gate import dual, reopen
from test_dual_engine_planner import plan, request, reserve
from test_dual_engine_synthetic_transfer import settle
from test_persistent_job_journal import journal, queue, transition
from test_persistent_storage_reservations import store, admit
from test_storage_reservation import A, B, SA, SB, Provider
from test_synthetic_extraction import PAYLOAD


def prepared(dual, journal, store, *, reserved=True, older=False, wrong_volume=False,
             input_bytes=0, output_bytes=10):
    demand = StorageDemand("download", ByteBudget(A, len(PAYLOAD)),
                           ByteBudget(A, len(PAYLOAD)), ByteBudget(A, 0))
    queue(journal, demand, "download")
    dc = admit(store, demand, scopes=(SA,), provider=Provider(10000, 10000)).decision.reservation
    assert dc is not None
    transition(journal, "bind", job="download", reservation_id=dc.reservation_id)
    worker = SyntheticTransfer.create_dual(dual, "download", PAYLOAD, development_mode=True)
    with dual.hold_engine("download") as lease:
        result = worker.run_dual(dual, lease, plan(journal), confirmed=True, chunk_size=64)
    assert result.outcome == "completed", result.error
    finalizer = DualSyntheticFinalizer(dual, worker.dual_descriptor, result.ownership,
                                      PAYLOAD, development_mode=True)
    if older:
        reserve(journal, store, request("older", B), "extract", (SB,))
    demand = StorageDemand("extract", ByteBudget(B if wrong_volume else A, input_bytes),
                           ByteBudget(B, output_bytes), ByteBudget(B, 10))
    queue(journal, demand, "extract")
    xc = None
    if reserved:
        scopes = (SA, SB) if input_bytes and not wrong_volume else (SB,)
        xc = admit(store, demand, scopes=scopes, provider=Provider(10000, 10000)).decision.reservation
        assert xc is not None
        transition(journal, "bind", job="extract", reservation_id=xc.reservation_id)
    handoff = ReviewedLinkedQueueHandoff(finalizer, "extract", development_mode=True)
    return worker, finalizer, handoff, dc, xc


def explicit_settle(dual, journal, kind, owner):
    with dual.hold_engine(kind) as lease:
        with dual.admission(lease) as a:
            recovered = a.recover_reviewed(plan(journal), owner.job_id, owner.attempt_id,
                                owner.reservation_id, reason="Fixture writer joined",
                                writes_stopped=True, confirmed=True)
        settle(dual, lease, recovered)


def publish_and_settle(dual, journal, finalizer, handoff):
    review = handoff.review_next()
    assert review.stage == "publication_required"
    assert handoff.confirm_next(review, confirmed=True).status == "validated_final"
    explicit_settle(dual, journal, "download", finalizer._owner)


def test_full_reviewed_handoff_preserves_both_separate_settlement_boundaries(dual, journal, store):
    worker, finalizer, handoff, dc, xc = prepared(dual, journal, store)
    before = journal.history(), store.history()
    publication = handoff.review_next()
    assert publication.stage == "publication_required" and publication.source is None
    assert (journal.history(), store.history()) == before
    assert not finalizer.target_path.exists()
    assert handoff.confirm_next(publication, confirmed=True).status == "validated_final"
    assert (journal.history(), store.history()) == before
    assert store.outstanding == (dc, xc)
    review = handoff.review_next()
    assert review.stage == "download_settlement_required" and review.source is not None
    with pytest.raises(ValueError, match="actionable"):
        handoff.confirm_next(review, confirmed=True)
    explicit_settle(dual, journal, "download", finalizer._owner)
    assert store.outstanding == (xc,)
    before = journal.history(), store.history()
    review = handoff.review_next()
    assert review.stage == "extraction_ready"
    assert review.source.archive_sha256 == finalizer._descriptor.sha256
    assert (journal.history(), store.history()) == before
    result = handoff.confirm_next(review, confirmed=True)
    assert result.outcome == "completed", result.error
    assert (result.folder / "first.bin").read_bytes() == b"abc"
    assert (result.folder / "second.bin").read_bytes() == b"defg"
    assert worker.partial_path.read_bytes() == finalizer.target_path.read_bytes() == PAYLOAD
    assert store.outstanding == (xc,)
    review = handoff.review_next()
    assert review.stage == "extraction_settlement_required"
    with pytest.raises(ValueError, match="actionable"):
        handoff.confirm_next(review, confirmed=True)
    explicit_settle(dual, journal, "extract", result.ownership)
    assert not store.outstanding
    before = journal.history(), store.history()
    assert handoff.review_next().stage == "complete"
    opened = reopen(dual, journal, store)
    restored = DualSyntheticFinalizer(opened, worker.dual_descriptor, finalizer._owner,
                                    PAYLOAD, development_mode=True)
    another = ReviewedLinkedQueueHandoff(restored, "extract", development_mode=True)
    assert another.review_next().stage == "complete"
    assert (journal.history(), store.history()) == before
    (result.folder / "first.bin").write_bytes(b"xxx")
    assert another.review_next().stage == "review_required"
    assert (journal.history(), store.history()) == before


@pytest.mark.parametrize("mode", ["unconfirmed", "forged", "stale", "superseded", "busy"])
def test_publication_requires_exact_action_and_unchanged_queue(dual, journal, store, mode):
    _, f, h, dc, xc = prepared(dual, journal, store)
    review = h.review_next()
    if mode == "stale":
        queue(journal, request("later"), "download")
    elif mode == "superseded":
        h.review_next()
    before = journal.history(), store.history()
    if mode == "busy":
        with dual.hold_engine("extract"):
            with pytest.raises(WorkerBusyError):
                h.confirm_next(review, confirmed=True)
    else:
        error = PermissionError if mode == "unconfirmed" else ValueError
        with pytest.raises(error):
            h.confirm_next(replace(review) if mode == "forged" else review,
                           confirmed=mode != "unconfirmed")
    assert not f._artifacts()
    assert (journal.history(), store.history()) == before
    assert store.outstanding == (dc, xc)


@pytest.mark.parametrize("mode", ["stale", "changed_source", "forged"])
def test_extraction_refuses_invalidated_queue_action(dual, journal, store, mode):
    _, f, h, _, xc = prepared(dual, journal, store)
    publish_and_settle(dual, journal, f, h)
    review = h.review_next()
    assert review.stage == "extraction_ready"
    if mode == "stale":
        queue(journal, request("later"), "download")
    elif mode == "changed_source":
        f.target_path.write_bytes(b"x" * len(PAYLOAD))
    before = journal.history(), store.history()
    with pytest.raises(ValueError):
        h.confirm_next(replace(review) if mode == "forged" else review, confirmed=True)
    assert (journal.history(), store.history()) == before
    assert store.outstanding == (xc,)
    assert not tuple(dual.store.locks[0].path.parent.glob("gam-extraction-fixture-*"))


@pytest.mark.parametrize("options,stage", [({"reserved": False}, "awaiting_reservation"),
                                            ({"older": True}, "waiting_fifo")])
def test_no_implicit_reservation_or_fifo_bypass(dual, journal, store, options, stage):
    _, f, h, _, _ = prepared(dual, journal, store, **options)
    publish_and_settle(dual, journal, f, h)
    before = journal.history(), store.history()
    review = h.review_next()
    assert review.stage == stage
    with pytest.raises(ValueError, match="actionable"):
        h.confirm_next(review, confirmed=True)
    assert (journal.history(), store.history()) == before
    assert not tuple(dual.store.locks[0].path.parent.glob("gam-extraction-fixture-*"))


@pytest.mark.parametrize("options", [{"wrong_volume": True}, {"input_bytes": 1}, {"output_bytes": 1}])
def test_wrong_linked_demand_prevents_action(dual, journal, store, options):
    _, f, h, _, _ = prepared(dual, journal, store, **options)
    before = journal.history(), store.history()
    with pytest.raises(ValueError):
        h.review_next()
    assert not f._artifacts()
    assert (journal.history(), store.history()) == before


def test_unpublished_settled_source_is_not_adopted(dual, journal, store):
    _, f, h, _, xc = prepared(dual, journal, store)
    explicit_settle(dual, journal, "download", f._owner)
    before = journal.history(), store.history()
    review = h.review_next()
    assert review.stage == "review_required"
    with pytest.raises(ValueError, match="actionable"):
        h.confirm_next(review, confirmed=True)
    assert not f._artifacts() and store.outstanding == (xc,)
    assert (journal.history(), store.history()) == before


def test_explicit_development_mode_and_distinct_target(dual, journal, store):
    _, f, _, _, _ = prepared(dual, journal, store)
    with pytest.raises(PermissionError):
        ReviewedLinkedQueueHandoff(f, "extract")
    with pytest.raises(ValueError):
        ReviewedLinkedQueueHandoff(f, "download", development_mode=True)


def test_ambiguous_publication_artifact_preserved(dual, journal, store):
    _, f, h, dc, xc = prepared(dual, journal, store)
    f.target_path.write_bytes(b"competing file")
    before = journal.history(), store.history()
    with pytest.raises(ValueError):
        h.review_next()
    assert f.target_path.read_bytes() == b"competing file"
    assert (journal.history(), store.history()) == before
    assert store.outstanding == (dc, xc)


def test_unrelated_unmatched_claim_blocks_handoff(dual, journal, store):
    _, f, h, dc, xc = prepared(dual, journal, store)
    orphan = admit(store, request("orphan", B), scopes=(SB,)).decision.reservation
    assert orphan is not None
    before = journal.history(), store.history()
    review = h.review_next()
    assert review.stage == "review_required"
    with pytest.raises(ValueError, match="actionable"):
        h.confirm_next(review, confirmed=True)
    assert not f._artifacts()
    assert (journal.history(), store.history()) == before
    assert store.outstanding == (dc, xc, orphan)
