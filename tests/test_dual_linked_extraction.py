"""Verified sequential dual download-to-extraction workflow, synthetic only."""
from dataclasses import replace
import json

import pytest

from game_archive_manager.library.synthetic_transfer import SyntheticTransfer
from game_archive_manager.library.dual_synthetic_finalization import DualSyntheticFinalizer
from game_archive_manager.library.synthetic_extraction import SyntheticExtraction
from game_archive_manager.library.extraction_recovery import inspect_dual_extraction
from game_archive_manager.library.cooperative_worker_gate import WorkerBusyError
from game_archive_manager.library.storage_reservation import ByteBudget, StorageDemand
from test_dual_engine_lifetime_gate import dual, reopen
from test_dual_engine_planner import plan, request
from test_dual_engine_synthetic_transfer import settle
from test_persistent_job_journal import journal, queue, transition
from test_persistent_storage_reservations import store, admit
from test_storage_reservation import A, B, SA, SB, Provider
from test_synthetic_extraction import PAYLOAD


def prepared(dual, journal, store, *, settled=True, wrong_volume=False, input_bytes=0):
    demand = StorageDemand("download", ByteBudget(A, len(PAYLOAD)),
                           ByteBudget(A, len(PAYLOAD)), ByteBudget(A, 0))
    queue(journal, demand, "download")
    claim = admit(store, demand, scopes=(SA,), provider=Provider(10000, 10000)).decision.reservation
    assert claim is not None
    transition(journal, "bind", job="download", reservation_id=claim.reservation_id)
    worker = SyntheticTransfer.create_dual(dual, "download", PAYLOAD, development_mode=True)
    with dual.hold_engine("download") as lease:
        result = worker.run_dual(dual, lease, plan(journal), confirmed=True, chunk_size=64)
    assert result.outcome == "completed", result.error
    f = DualSyntheticFinalizer(dual, worker.dual_descriptor, result.ownership, PAYLOAD,
                               development_mode=True)
    f.confirm(f.preview(), confirmed=True)
    if settled:
        with dual.hold_engine("download") as lease:
            with dual.admission(lease) as a:
                owner = a.recover_reviewed(plan(journal), "download", result.ownership.attempt_id,
                        claim.reservation_id, reason="Fixture writer joined",
                        writes_stopped=True, confirmed=True)
            settle(dual, lease, owner)
    extraction = StorageDemand("extract", ByteBudget(B if wrong_volume else A, input_bytes),
                               ByteBudget(B, 10), ByteBudget(B, 10))
    queue(journal, extraction, "extract")
    scopes = (SA, SB) if input_bytes and not wrong_volume else (SB,)
    xc = admit(store, extraction, scopes=scopes,
               provider=Provider(10000, 10000)).decision.reservation
    assert xc is not None
    transition(journal, "bind", job="extract", reservation_id=xc.reservation_id)
    return worker, f, xc


def linked(f):
    return SyntheticExtraction.from_dual_finalized(f, "extract", development_mode=True)


def test_verified_linked_extraction_and_historical_inspection(dual, journal, store):
    transfer, f, xc = prepared(dual, journal, store)
    worker = linked(f)
    before = journal.history(), store.history()
    preview = worker.preview_dual_linked()
    assert (journal.history(), store.history()) == before
    assert preview.source.input_volume_id == A
    assert preview.source.archive_sha256 == preview.archive.archive_sha256
    result = worker.confirm_dual_linked(preview, confirmed=True)
    assert result.outcome == "completed", result.error
    assert (result.folder / "first.bin").read_bytes() == b"abc"
    assert (result.folder / "second.bin").read_bytes() == b"defg"
    assert transfer.partial_path.read_bytes() == f.target_path.read_bytes() == PAYLOAD
    intent = json.loads((result.folder / ".extraction.intent.json").read_bytes())
    assert intent["finalized_source"]["archive_sha256"] == preview.source.archive_sha256
    assert intent["finalized_source"]["ownership"]["job_id"] == "download"
    assert store.outstanding == (xc,)
    assert journal.jobs[-1].state == "stopped"
    before = journal.history(), store.history()
    assert inspect_dual_extraction(dual, result.ownership, PAYLOAD,
            finalizer=f, development_mode=True).status == "validated_complete"
    assert inspect_dual_extraction(dual, result.ownership, PAYLOAD,
            development_mode=True).status == "review_required"
    assert (journal.history(), store.history()) == before
    with dual.hold_engine("extract") as lease:
        with dual.admission(lease) as a:
            owner = a.recover_reviewed(plan(journal), "extract", result.ownership.attempt_id,
                         xc.reservation_id, reason="Fixture writer joined",
                         writes_stopped=True, confirmed=True)
        settle(dual, lease, owner)
    reopened = reopen(dual, journal, store)
    reopened_finalizer = DualSyntheticFinalizer(reopened, transfer.dual_descriptor,
                        preview.source.ownership, PAYLOAD, development_mode=True)
    assert not store.outstanding
    assert inspect_dual_extraction(reopened, result.ownership, PAYLOAD,
            finalizer=reopened_finalizer, development_mode=True).status == "validated_complete"
    f.target_path.write_bytes(b"x" * len(PAYLOAD))
    assert inspect_dual_extraction(reopened, result.ownership, PAYLOAD,
            finalizer=reopened_finalizer, development_mode=True).status == "review_required"


@pytest.mark.parametrize("options", [{"settled": False}, {"wrong_volume": True}, {"input_bytes": 1}])
def test_unsettled_or_wrong_input_reservation_refused(dual, journal, store, options):
    _, f, _ = prepared(dual, journal, store, **options)
    worker = linked(f)
    before = journal.history(), store.history()
    with pytest.raises(ValueError):
        worker.preview_dual_linked()
    assert (journal.history(), store.history()) == before
    assert not tuple(dual.store.locks[0].path.parent.glob("gam-extraction-fixture-*"))


@pytest.mark.parametrize("mode", ["unconfirmed", "forged", "stale", "changed", "busy_download", "busy_extract"])
def test_refusals_do_not_start_linked_job(dual, journal, store, mode):
    _, f, _ = prepared(dual, journal, store)
    worker = linked(f)
    preview = worker.preview_dual_linked()
    if mode == "stale":
        queue(journal, request("later"), "download")
    elif mode == "changed":
        f.target_path.write_bytes(b"x" * len(PAYLOAD))
    before = journal.history(), store.history()
    if mode.startswith("busy_"):
        with dual.hold_engine(mode.removeprefix("busy_")):
            with pytest.raises(WorkerBusyError):
                worker.confirm_dual_linked(preview, confirmed=True)
    else:
        error = PermissionError if mode == "unconfirmed" else ValueError
        with pytest.raises(error):
            worker.confirm_dual_linked(replace(preview) if mode == "forged" else preview,
                                       confirmed=mode != "unconfirmed")
    assert (journal.history(), store.history()) == before
    assert not tuple(dual.store.locks[0].path.parent.glob("gam-extraction-fixture-*"))


def test_source_tampering_during_attempt_preserves_claim_and_no_certification(dual, journal, store):
    _, f, xc = prepared(dual, journal, store)
    worker = linked(f)
    def tamper(p):
        if p.members_completed == 1:
            f.target_path.write_bytes(b"x" * len(PAYLOAD))
    result = worker.confirm_dual_linked(worker.preview_dual_linked(), confirmed=True,
                                        on_progress=tamper)
    assert result.outcome == "failed" and result.receipt_path is None
    assert store.outstanding == (xc,)
    assert (result.folder / "first.bin").read_bytes() == b"abc"
    assert inspect_dual_extraction(dual, result.ownership, PAYLOAD,
            finalizer=f, development_mode=True).status == "review_required"


def test_linked_worker_cannot_use_standalone_entrypoint(dual, journal, store):
    _, f, _ = prepared(dual, journal, store)
    worker = linked(f)
    with dual.hold_engine("extract") as lease:
        with pytest.raises(ValueError, match="standalone"):
            worker.preview_dual(lease)
    with pytest.raises(PermissionError):
        SyntheticExtraction.from_dual_finalized(f, "extract")


def test_linked_cancellation_preserves_source_and_retains_claim(dual, journal, store):
    transfer, f, xc = prepared(dual, journal, store)
    worker = linked(f)
    result = worker.confirm_dual_linked(worker.preview_dual_linked(), confirmed=True,
                    should_cancel=lambda p: p.members_completed == 1)
    assert result.outcome == "cancelled" and result.receipt_path is None
    assert (result.folder / "first.bin").read_bytes() == b"abc"
    assert not (result.folder / "second.bin").exists()
    assert transfer.partial_path.read_bytes() == f.target_path.read_bytes() == PAYLOAD
    assert store.outstanding == (xc,)
    assert inspect_dual_extraction(dual, result.ownership, PAYLOAD,
            finalizer=f, development_mode=True).status == "review_required"
