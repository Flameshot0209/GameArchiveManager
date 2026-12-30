"""Verified synthetic dual publication under both engine exclusions."""
from dataclasses import replace
from hashlib import sha256

import pytest

from game_archive_manager.library import dual_synthetic_finalization as module
from game_archive_manager.library.dual_synthetic_finalization import DualSyntheticFinalizer
from game_archive_manager.library.synthetic_transfer import SyntheticTransfer
from game_archive_manager.library.cooperative_worker_gate import WorkerBusyError
from game_archive_manager.library.storage_reservation import ByteBudget, StorageDemand
from test_dual_engine_lifetime_gate import dual, reopen
from test_dual_engine_synthetic_transfer import settle, PAYLOAD
from test_dual_engine_planner import reserve, plan, request
from test_persistent_job_journal import journal, queue
from test_persistent_storage_reservations import store
from test_storage_reservation import A, SA


def prepared(dual, journal, store, *, budget=len(PAYLOAD), cancelled=False):
    claim = reserve(journal, store, StorageDemand("copy", ByteBudget(A, len(PAYLOAD)),
                    ByteBudget(A, budget), ByteBudget(A, 0)), "download", (SA,))
    worker = SyntheticTransfer.create_dual(dual, "copy", PAYLOAD, development_mode=True)
    with dual.hold_engine("download") as lease:
        result = worker.run_dual(dual, lease, plan(journal), confirmed=True, chunk_size=5,
                                 should_cancel=lambda p: cancelled and p.bytes_written == 5)
    assert result.outcome == ("cancelled" if cancelled else "completed"), result
    finalizer = DualSyntheticFinalizer(dual, worker.dual_descriptor, result.ownership,
                                      PAYLOAD, development_mode=True)
    return worker, result, claim, finalizer


def release(dual, journal, result, claim):
    with dual.hold_engine("download") as lease:
        with dual.admission(lease) as a:
            owner = a.recover_reviewed(plan(journal), result.ownership.job_id,
                                       result.ownership.attempt_id, claim.reservation_id,
                                       reason="Fixture writer joined", writes_stopped=True, confirmed=True)
        settle(dual, lease, owner)


def test_verified_publication_preserves_partial_and_claim(dual, journal, store):
    worker, result, claim, f = prepared(dual, journal, store)
    before = journal.history(), store.history()
    partial_id = worker.partial_path.stat().st_ino
    assert f.inspect().status == "not_finalized"
    review = f.preview()
    assert review.sha256 == sha256(PAYLOAD).hexdigest()
    assert review.byte_count == len(PAYLOAD)
    assert not f.target_path.exists()
    report = f.confirm(review, confirmed=True)
    assert report.status == "validated_final"
    assert f.target_path.read_bytes() == worker.partial_path.read_bytes() == PAYLOAD
    assert f.target_path.stat().st_ino != partial_id
    assert worker.partial_path.stat().st_ino == partial_id
    assert f.inspect() == report
    assert (journal.history(), store.history()) == before and store.outstanding == (claim,)
    release(dual, journal, result, claim)
    reopened = DualSyntheticFinalizer(reopen(dual, journal, store), worker.dual_descriptor,
                                     result.ownership, PAYLOAD, development_mode=True)
    assert reopened.inspect() == report
    assert not store.outstanding


@pytest.mark.parametrize("mode", ["budget", "released", "cancelled"])
def test_requires_exact_completed_outstanding_budget(dual, journal, store, mode):
    worker, result, claim, f = prepared(dual, journal, store,
        budget=1 if mode == "budget" else len(PAYLOAD), cancelled=mode == "cancelled")
    if mode == "released":
        release(dual, journal, result, claim)
    before = journal.history(), store.history()
    with pytest.raises(ValueError):
        f.preview()
    assert not f._artifacts()
    assert (journal.history(), store.history()) == before


@pytest.mark.parametrize("mode", ["unconfirmed", "forged", "stale", "changed", "conflict"])
def test_refusals_preserve_existing_artifacts(dual, journal, store, mode):
    worker, result, claim, f = prepared(dual, journal, store)
    review = f.preview()
    if mode == "stale":
        queue(journal, request("later"), "download")
    elif mode == "changed":
        worker.partial_path.write_bytes(b"x" * len(PAYLOAD))
    elif mode == "conflict":
        f.target_path.write_bytes(b"keep")
    before = journal.history(), store.history()
    error = PermissionError if mode == "unconfirmed" else FileExistsError if mode == "conflict" else ValueError
    with pytest.raises(error):
        f.confirm(replace(review) if mode == "forged" else review, confirmed=mode != "unconfirmed")
    assert f._artifacts() == ((module._OUTPUT,) if mode == "conflict" else ())
    if mode == "conflict":
        assert f.target_path.read_bytes() == b"keep"
    assert (journal.history(), store.history()) == before and store.outstanding == (claim,)


@pytest.mark.parametrize("kind", ["download", "extract"])
def test_busy_engine_refuses_publication(dual, journal, store, kind):
    worker, result, claim, f = prepared(dual, journal, store)
    review = f.preview()
    before = journal.history(), store.history()
    with dual.hold_engine(kind):
        with pytest.raises(WorkerBusyError):
            f.confirm(review, confirmed=True)
    assert not f._artifacts()
    assert (journal.history(), store.history()) == before


@pytest.mark.parametrize("phase", ["output", "receipt"])
def test_link_failure_preserves_ambiguous_artifacts(dual, journal, store, monkeypatch, phase):
    worker, result, claim, f = prepared(dual, journal, store)
    review = f.preview()
    original = module._publish
    def fail(stage, target, identity):
        if target.name == (module._OUTPUT if phase == "output" else module._RECEIPT):
            raise OSError("Fixture publication failure")
        return original(stage, target, identity)
    monkeypatch.setattr(module, "_publish", fail)
    before = journal.history(), store.history()
    with pytest.raises(OSError, match="Fixture publication failure"):
        f.confirm(review, confirmed=True)
    assert f.inspect().status == "review_required"
    assert f._path(module._INTENT).is_file()
    assert worker.partial_path.read_bytes() == PAYLOAD
    assert (journal.history(), store.history()) == before and store.outstanding == (claim,)
    with pytest.raises(FileExistsError):
        f.preview()


@pytest.mark.parametrize("change", ["output", "receipt", "replacement"])
def test_changed_publication_not_certified(dual, journal, store, change):
    worker, result, claim, f = prepared(dual, journal, store)
    f.confirm(f.preview(), confirmed=True)
    if change == "output":
        f.target_path.write_bytes(b"x" * len(PAYLOAD))
    elif change == "receipt":
        f._path(module._RECEIPT).write_bytes(b"{}")
    else:
        f.target_path.rename(f._path("preserved-output"))
        f.target_path.write_bytes(PAYLOAD)
    before = journal.history(), store.history()
    assert f.inspect().status == "review_required"
    assert (journal.history(), store.history()) == before and store.outstanding == (claim,)


@pytest.mark.parametrize("boundary", ["intent", "output_stage", "receipt_stage"])
def test_intervening_history_change_stops_publication(dual, journal, store, monkeypatch, boundary):
    """An out-of-band fixture history append must invalidate the reviewed write."""
    worker, result, claim, f = prepared(dual, journal, store)
    review = f.preview()
    original = module._write_exclusive
    target = {"intent": module._INTENT, "output_stage": module._STAGE,
              "receipt_stage": module._RECEIPT_STAGE}[boundary]

    def changed(path, data):
        identity = original(path, data)
        if path.name == target:
            queue(journal, request("intervening"), "download")
        return identity

    monkeypatch.setattr(module, "_write_exclusive", changed)
    ledger = store.history()
    jobs = journal.history()
    with pytest.raises(ValueError, match="Publication evidence changed"):
        f.confirm(review, confirmed=True)
    assert journal.history()[:-1] == jobs
    assert journal.history()[-1].record.demand.job_id == "intervening"
    assert store.history() == ledger and store.outstanding == (claim,)
    assert worker.partial_path.read_bytes() == PAYLOAD
    assert f._path(target).is_file()
    assert not f._path(module._RECEIPT).exists()
    assert f.target_path.exists() == (boundary == "receipt_stage")
    assert f.inspect().status == "review_required"
    with pytest.raises(FileExistsError):
        f.preview()


def test_competing_target_created_at_publication_is_preserved(dual, journal, store, monkeypatch):
    worker, result, claim, f = prepared(dual, journal, store)
    review = f.preview()
    original = module._publish

    def collide(stage, target, identity):
        if target == f.target_path:
            target.write_bytes(b"competing fixture")
        return original(stage, target, identity)

    monkeypatch.setattr(module, "_publish", collide)
    before = journal.history(), store.history()
    with pytest.raises(FileExistsError):
        f.confirm(review, confirmed=True)
    assert f.target_path.read_bytes() == b"competing fixture"
    assert f._path(module._STAGE).read_bytes() == PAYLOAD
    assert worker.partial_path.read_bytes() == PAYLOAD
    assert f.inspect().status == "review_required"
    assert (journal.history(), store.history()) == before and store.outstanding == (claim,)
