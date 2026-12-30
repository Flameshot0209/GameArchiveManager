"""Restart inspection uses exact generated input and durable historical evidence."""
from contextlib import closing
from dataclasses import replace
import json
import os
import shutil
from uuid import uuid4

import pytest

from game_archive_manager.library import extraction_recovery as recovery
from game_archive_manager.library import cooperative_worker_gate as gate_module
from game_archive_manager.library.cooperative_worker_gate import AttemptOwnership, WorkerBusyError
from game_archive_manager.library.persistent_job_journal import PersistentJobJournal
from test_cooperative_worker_gate import gate, open_gate
from test_persistent_job_journal import journal
from test_persistent_storage_reservations import store, reopen
from test_synthetic_extraction import PAYLOAD, ready_extract, extraction, folders
from test_zip_fixture import archive


def inspect(gate, owner, payload=PAYLOAD):
    return recovery.inspect_extraction(gate, owner, payload, development_mode=True)


def complete(gate, journal, store):
    claim = ready_extract(journal, store)
    worker = extraction(gate)
    result = worker.confirm(worker.preview(), confirmed=True)
    assert result.outcome == "completed", result.error
    return result, claim


def test_restart_verified_after_reopen_and_release(gate, journal, store):
    result, claim = complete(gate, journal, store)
    report = inspect(gate, result.ownership)
    assert report.status == "validated_complete"
    assert report.folder == result.folder and report.outcome == "completed"
    assert report.member_count == 3 and report.byte_count == 7
    assert result.folder.name == recovery._PREFIX + result.ownership.attempt_id
    assert report.archive_sha256 == recovery._digest(PAYLOAD)
    with gate.hold() as session:
        session.release_stopped("one", result.ownership.attempt_id, reason="Fixture stopped",
                                writes_stopped=True, confirmed=True)
        session.acknowledge_release("one", result.ownership.attempt_id,
                                    reason="Fixture release", confirmed=True)
    with closing(reopen(store)) as ledger, closing(PersistentJobJournal.open(
            journal.store, ledger, development_mode=True)) as jobs:
        other = open_gate(gate, jobs, ledger)
        before = jobs.history(), ledger.history()
        files = {p.name: (p.stat().st_ino, p.read_bytes()) for p in result.folder.iterdir()}
        assert inspect(other, result.ownership) == report
        assert (jobs.history(), ledger.history()) == before
        assert {p.name: (p.stat().st_ino, p.read_bytes())
                for p in result.folder.iterdir()} == files
        assert not ledger.outstanding


@pytest.mark.parametrize("change", ["member_content", "member_missing", "member_replaced",
    "receipt_missing", "receipt_content", "receipt_replaced", "intent_missing",
    "intent_content", "intent_replaced", "extra", "stage", "directory_replaced",
    "member_hardlink", "member_and_receipt_rewritten"])
def test_conflicting_output_is_never_certified(gate, journal, store, change):
    result, claim = complete(gate, journal, store)
    folder = result.folder
    parent = folder.parent
    member = folder / "first.bin"
    intent = folder / recovery._INTENT
    receipt = folder / recovery._RECEIPT
    if change == "member_content":
        member.write_bytes(b"xyz")
    elif change == "member_missing":
        member.rename(parent / "preserved-member")
    elif change == "member_replaced":
        member.rename(parent / "preserved-member")
        member.write_bytes(b"abc")
    elif change == "receipt_missing":
        receipt.rename(parent / "preserved-receipt")
    elif change == "receipt_content":
        receipt.write_bytes(b"{}")
    elif change == "receipt_replaced":
        data = receipt.read_bytes()
        receipt.rename(parent / "preserved-receipt")
        receipt.write_bytes(data)
    elif change == "intent_missing":
        intent.rename(parent / "preserved-intent")
    elif change == "intent_content":
        intent.write_bytes(b"{}")
    elif change == "intent_replaced":
        data = intent.read_bytes()
        intent.rename(parent / "preserved-intent")
        intent.write_bytes(data)
    elif change == "extra":
        (folder / "unknown.bin").write_bytes(b"x")
    elif change == "stage":
        (folder / recovery._STAGE).write_bytes(b"x")
    elif change == "directory_replaced":
        preserved = parent / "preserved-folder"
        folder.rename(preserved)
        shutil.copytree(preserved, folder)
    elif change == "member_hardlink":
        os.link(member, parent / "preserved-hardlink")
    else:
        member.rename(parent / "preserved-member")
        member.write_bytes(b"abc")
        data = json.loads(receipt.read_bytes())
        data["members"][0]["identity"] = [member.stat().st_dev, member.stat().st_ino]
        receipt.write_bytes(recovery._encode(data))
    before = journal.history(), store.history()
    report = inspect(gate, result.ownership)
    assert report.status == "review_required" and report.reason
    assert report.outcome == "completed"
    assert report.member_count is None and report.archive_sha256 is None
    assert (journal.history(), store.history()) == before and store.outstanding == (claim,)


def test_wrong_archive_rejected_even_with_same_member_content(gate, journal, store):
    result, _ = complete(gate, journal, store)
    import zipfile
    other = archive([("first.bin", b"abc"), ("second.bin", b"defg"), ("empty.txt", b"")],
                    zipfile.ZIP_DEFLATED)
    assert other != PAYLOAD
    report = inspect(gate, result.ownership, other)
    assert report.status == "review_required" and "source mismatch" in report.reason


@pytest.mark.parametrize("threshold", [0, 1])
def test_cancelled_attempt_does_not_become_complete(gate, journal, store, threshold):
    claim = ready_extract(journal, store)
    worker = extraction(gate)
    result = worker.confirm(worker.preview(), confirmed=True,
                            should_cancel=lambda p: p.members_completed >= threshold)
    report = inspect(gate, result.ownership)
    assert report.status == "review_required" and report.outcome == "cancelled"
    assert report.folder.exists() == bool(threshold)
    assert store.outstanding == (claim,)


def test_interrupted_attempt_preserves_intent_and_partial(gate, journal, store):
    claim = ready_extract(journal, store)
    worker = extraction(gate)
    owners = []

    def interrupt(p):
        owners.append(p.ownership)
        if p.members_completed == 1:
            raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        worker.confirm(worker.preview(), confirmed=True, on_progress=interrupt)
    report = inspect(gate, owners[-1])
    assert report.status == "review_required" and report.outcome is None
    assert (report.folder / recovery._INTENT).is_file()
    assert (report.folder / "first.bin").read_bytes() == b"abc"
    assert journal.jobs[0].state == "started" and store.outstanding == (claim,)


def test_receipt_before_stop_is_not_completion(gate, journal, store, monkeypatch):
    claim = ready_extract(journal, store)
    worker = extraction(gate)
    owners = []

    def fail_stop(*args, **kwargs):
        raise OSError("Synthetic stop commit gap")

    monkeypatch.setattr(gate_module._WorkerSession, "stop", fail_stop)
    with pytest.raises(OSError, match="commit gap"):
        worker.confirm(worker.preview(), confirmed=True,
                       on_progress=lambda p: owners.append(p.ownership))
    report = inspect(gate, owners[-1])
    assert report.status == "review_required" and report.outcome is None
    assert (report.folder / recovery._RECEIPT).is_file()
    assert (report.folder / "second.bin").read_bytes() == b"defg"
    assert journal.jobs[0].state == "started" and store.outstanding == (claim,)


def test_legacy_completed_job_is_not_adopted(gate, journal, store):
    ready_extract(journal, store)
    with gate.hold() as session:
        owner = session.start("one", reason="Synthetic ZIP extraction start", confirmed=True)
        session.stop(owner, outcome="completed", reason="Synthetic ZIP extraction completed",
                     writes_stopped=True, confirmed=True)
    report = inspect(gate, owner)
    assert report.status == "review_required" and "Unbound historical" in report.reason
    assert not folders(gate)


def test_attempt_directory_conflict_is_not_overwritten(gate, journal, store):
    claim = ready_extract(journal, store)
    worker = extraction(gate)
    def conflict(p):
        folder = recovery._folder(gate, p.ownership)
        folder.mkdir()
        (folder / "preserve.bin").write_bytes(b"keep")

    result = worker.confirm(worker.preview(), confirmed=True, on_progress=conflict)
    assert result.outcome == "failed" and result.folder is None
    report = inspect(gate, result.ownership)
    assert report.status == "review_required" and report.outcome == "failed"
    assert (report.folder / "preserve.bin").read_bytes() == b"keep"
    assert store.outstanding == (claim,)


def test_exact_owner_development_permission_and_exclusion(gate, journal, store):
    result, _ = complete(gate, journal, store)
    owner = result.ownership
    with pytest.raises(PermissionError):
        recovery.inspect_extraction(gate, owner, PAYLOAD, development_mode=1)
    with pytest.raises(ValueError):
        inspect(gate, replace(owner, attempt_id="../unrelated"))
    for wrong in (replace(owner, reservation_id=str(uuid4())),
                  replace(owner, attempt_id=str(uuid4())),
                  replace(owner, job_id="another")):
        with pytest.raises(ValueError, match="historical extraction"):
            inspect(gate, wrong)
    with gate.hold():
        with pytest.raises(WorkerBusyError):
            inspect(gate, owner)
    assert inspect(gate, owner).status == "validated_complete"


@pytest.mark.parametrize("method", ["BZIP2", "LZMA", "ZSTANDARD"])
def test_compressed_zip_verified_extraction_and_restart(gate, journal, store, method):
    import zipfile
    payload = archive([("first.bin", b"abc"), ("second.bin", b"defg"),
                       ("empty.txt", b"")], getattr(zipfile, "ZIP_" + method))
    claim = ready_extract(journal, store)
    worker = extraction(gate, payload)
    before = journal.history(), store.history()
    plan = worker.preview()
    assert plan.archive.expanded_bytes == 7
    assert (journal.history(), store.history()) == before and not folders(gate)
    result = worker.confirm(plan, confirmed=True)
    assert result.outcome == "completed", result.error
    assert result.members_completed == 3 and result.bytes_completed == 7
    assert (result.folder / "first.bin").read_bytes() == b"abc"
    assert (result.folder / "second.bin").read_bytes() == b"defg"
    assert (result.folder / "empty.txt").read_bytes() == b""
    assert store.outstanding == (claim,)
    report = inspect(gate, result.ownership, payload)
    assert report.status == "validated_complete"
    assert report.archive_sha256 == recovery._digest(payload)
    with gate.hold() as session:
        session.release_stopped("one", result.ownership.attempt_id,
                                reason="Fixture stopped", writes_stopped=True,
                                confirmed=True)
        session.acknowledge_release("one", result.ownership.attempt_id,
                                    reason="Fixture release", confirmed=True)
    with closing(reopen(store)) as ledger, closing(PersistentJobJournal.open(
            journal.store, ledger, development_mode=True)) as jobs:
        other = open_gate(gate, jobs, ledger)
        before = jobs.history(), ledger.history()
        assert inspect(other, result.ownership, payload) == report
        assert (jobs.history(), ledger.history()) == before
        assert not ledger.outstanding
