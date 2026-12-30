"""End-to-end generated ZIP download, finalization, extraction and restart."""
from contextlib import closing
from dataclasses import replace
import json
import zipfile

import pytest

from game_archive_manager.library.synthetic_transfer import SyntheticTransfer
from game_archive_manager.library.synthetic_finalization import SyntheticFinalizer
from game_archive_manager.library.synthetic_extraction import SyntheticExtraction
from game_archive_manager.library.extraction_recovery import inspect_extraction, _INTENT
from game_archive_manager.library.persistent_job_journal import PersistentJobJournal
from game_archive_manager.library.cooperative_worker_gate import WorkerBusyError
from test_cooperative_worker_gate import gate, open_gate
from test_persistent_job_journal import journal, queue, transition
from test_persistent_storage_reservations import store, admit, reopen
from test_storage_reservation import A, B, SA, SB, Provider, demand
from test_transfer_checkpoints import opened
from test_synthetic_extraction import PAYLOAD, folders
from test_zip_fixture import archive


def reserve(journal, store, request, kind):
    queue(journal, request, kind=kind)
    needed = {volume for volume, _ in request.totals}
    scopes = tuple(scope for scope in (SA, SB) if scope.volume_id in needed)
    decision = admit(store, request, scopes=scopes,
                     provider=Provider(100000, 100000)).decision
    assert decision.admitted
    token = decision.reservation
    transition(journal, "bind", job=request.job_id, reservation_id=token.reservation_id)
    return token


def download(gate, journal, store, *, payload=PAYLOAD, finalize=True,
             job="download", output_volume=A, cancel=False):
    token = reserve(journal, store, demand(job, download=len(payload),
                    output=len(payload), scratch=0, output_volume=output_volume), "download")
    transfer = SyntheticTransfer.create(gate, job, payload,
                                         development_mode=True, checkpointed=True)
    result = transfer.run(gate, confirmed=True, chunk_size=128,
                          should_cancel=(lambda p: True) if cancel else None)
    assert result.outcome == ("cancelled" if cancel else "completed")
    finalizer = SyntheticFinalizer(opened(transfer, gate, payload), development_mode=True)
    if finalize:
        assert finalizer.confirm(finalizer.preview(), confirmed=True).status == "validated_final"
    return transfer, finalizer, result, token


def extraction_job(journal, store, *, input_volume=A, input_bytes=0, job="extract",
                   output=7, scratch=7):
    request = demand(job, download=input_bytes, output=output, scratch=scratch)
    request = replace(request, download=replace(request.download, volume_id=input_volume))
    return reserve(journal, store, request, "extract")


def worker(finalizer, job="extract"):
    return SyntheticExtraction.from_finalized(finalizer, job, development_mode=True)


def inspection(gate, owner, finalizer=None, payload=PAYLOAD):
    return inspect_extraction(gate, owner, payload, finalizer=finalizer, development_mode=True)


def release_attempt(gate, owner):
    with gate.hold() as session:
        session.release_stopped(owner.job_id, owner.attempt_id, reason="Fixture stopped",
                                writes_stopped=True, confirmed=True)
        session.acknowledge_release(owner.job_id, owner.attempt_id,
                                    reason="Fixture release", confirmed=True)


def test_sequential_pipeline_and_reopen(gate, journal, store):
    transfer, finalizer, downloaded, claim = download(gate, journal, store, output_volume=B)
    release_attempt(gate, downloaded.ownership)
    extraction_claim = extraction_job(journal, store, input_volume=B)
    before = journal.history(), store.history()
    service = worker(finalizer)
    plan = service.preview()
    assert (journal.history(), store.history()) == before and not folders(gate)
    assert plan.source.ownership == downloaded.ownership
    assert plan.source.input_volume_id == B
    assert plan.source.archive_sha256 == plan.archive.archive_sha256
    assert plan.source.byte_count == len(PAYLOAD)
    assert plan.job.reservation_id == extraction_claim.reservation_id
    result = service.confirm(plan, confirmed=True)
    assert result.outcome == "completed", result.error
    assert (result.folder / "first.bin").read_bytes() == b"abc"
    assert (result.folder / "second.bin").read_bytes() == b"defg"
    assert finalizer.target_path.read_bytes() == transfer.partial_path.read_bytes() == PAYLOAD
    intent = json.loads((result.folder / _INTENT).read_bytes())
    assert intent["version"] == 3
    assert intent["finalized_source"]["ownership"]["attempt_id"] == downloaded.ownership.attempt_id
    assert intent["finalized_source"]["receipt_sha256"] == plan.source.receipt_sha256
    assert plan.source.fingerprint in next(e.reason for e in journal.history()
        if e.action == "start" and e.record.attempt_id == result.ownership.attempt_id)
    assert store.outstanding == (extraction_claim,)
    assert inspection(gate, result.ownership).status == "review_required"
    report = inspection(gate, result.ownership, finalizer)
    assert report.status == "validated_complete"
    release_attempt(gate, result.ownership)
    with closing(reopen(store)) as ledger, closing(PersistentJobJournal.open(
            journal.store, ledger, development_mode=True)) as jobs:
        other = open_gate(gate, jobs, ledger)
        restored = SyntheticFinalizer(opened(transfer, other, PAYLOAD), development_mode=True)
        assert inspection(other, result.ownership, restored) == report
        assert not ledger.outstanding


def test_outstanding_completed_download_claim_is_retained(gate, journal, store):
    _, finalizer, _, claim = download(gate, journal, store)
    extract_claim = extraction_job(journal, store)
    service = worker(finalizer)
    result = service.confirm(service.preview(), confirmed=True)
    assert result.outcome == "completed", result.error
    assert set(store.outstanding) == {claim, extract_claim}


@pytest.mark.parametrize("kind", ["unfinalized", "cancelled", "invalid_zip"])
def test_unverified_or_unsupported_source_rejected(gate, journal, store, kind):
    payload = b"not a zip" if kind == "invalid_zip" else PAYLOAD
    _, finalizer, _, _ = download(gate, journal, store, payload=payload,
                                  finalize=kind == "invalid_zip", cancel=kind == "cancelled")
    with pytest.raises(ValueError):
        worker(finalizer)
    assert not folders(gate)


@pytest.mark.parametrize("input_volume,input_bytes,output,scratch", [
    (B, 0, 7, 7), (A, 1, 7, 7), (A, 0, 6, 7), (A, 0, 7, 6)])
def test_independent_reservation_and_input_volume(gate, journal, store,
                                                  input_volume, input_bytes, output, scratch):
    _, finalizer, _, _ = download(gate, journal, store)
    extraction_job(journal, store, input_volume=input_volume, input_bytes=input_bytes,
                   output=output, scratch=scratch)
    with pytest.raises(ValueError, match="input|budget"):
        worker(finalizer).preview()
    assert not folders(gate)


@pytest.mark.parametrize("change", ["output_content", "output_replaced", "receipt_missing",
    "receipt_replaced", "intent_replaced", "partial_content"])
def test_changed_source_refuses_confirmation_without_start(gate, journal, store, change):
    transfer, finalizer, _, _ = download(gate, journal, store)
    extraction_job(journal, store)
    service = worker(finalizer)
    plan = service.preview()
    if change == "output_content":
        finalizer.target_path.write_bytes(b"x" * len(PAYLOAD))
    elif change == "partial_content":
        transfer.partial_path.write_bytes(b"x" * len(PAYLOAD))
    else:
        path = (finalizer.target_path if change == "output_replaced"
                else finalizer._path("finalization.intent.json" if change == "intent_replaced"
                                     else "finalization.receipt.json"))
        data = path.read_bytes()
        path.rename(path.with_name("preserved-" + path.name))
        if change != "receipt_missing":
            path.write_bytes(data)
    before = journal.history(), store.history()
    with pytest.raises((ValueError, OSError)):
        service.confirm(plan, confirmed=True)
    assert (journal.history(), store.history()) == before
    assert not folders(gate)


def test_source_change_during_extraction_fails_without_completion(gate, journal, store):
    _, finalizer, _, _ = download(gate, journal, store)
    claim = extraction_job(journal, store)
    service = worker(finalizer)
    def mutate(progress):
        if progress.members_completed == 1:
            finalizer.target_path.write_bytes(b"x" * len(PAYLOAD))

    result = service.confirm(service.preview(), confirmed=True, on_progress=mutate)
    assert result.outcome == "failed" and result.receipt_path is None
    assert result.folder.is_dir() and (result.folder / "first.bin").read_bytes() == b"abc"
    assert claim in store.outstanding
    assert inspection(gate, result.ownership, finalizer).status == "review_required"


def test_wrong_finalized_download_cannot_validate_same_bytes(gate, journal, store):
    _, first, _, _ = download(gate, journal, store)
    _, second, _, _ = download(gate, journal, store, job="download2")
    extraction_job(journal, store)
    service = worker(first)
    result = service.confirm(service.preview(), confirmed=True)
    assert result.outcome == "completed", result.error
    assert inspection(gate, result.ownership, first).status == "validated_complete"
    assert inspection(gate, result.ownership, second).status == "review_required"


def test_linked_inspection_requires_unchanged_source(gate, journal, store):
    _, finalizer, _, _ = download(gate, journal, store)
    extraction_job(journal, store)
    service = worker(finalizer)
    result = service.confirm(service.preview(), confirmed=True)
    assert result.outcome == "completed", result.error
    finalizer.target_path.rename(finalizer.target_path.with_name("preserved-output"))
    assert inspection(gate, result.ownership, finalizer).status == "review_required"


def test_permissions_exact_gate_and_job(gate, journal, store):
    _, finalizer, _, _ = download(gate, journal, store)
    with pytest.raises(PermissionError):
        SyntheticExtraction.from_finalized(finalizer, "extract")
    with pytest.raises(ValueError, match="finalizer"):
        worker(object())
    with gate.hold():
        with pytest.raises(WorkerBusyError):
            worker(finalizer)
    with pytest.raises(ValueError, match="extraction job"):
        worker(finalizer, "download").preview()
    extraction_job(journal, store)
    service = worker(finalizer)
    plan = service.preview()
    with pytest.raises(ValueError, match="issued"):
        service.confirm(replace(plan), confirmed=True)
    result = service.confirm(plan, confirmed=True)
    assert result.outcome == "completed", result.error
    other = open_gate(gate, journal, store)
    assert inspection(other, result.ownership, finalizer).status == "review_required"
