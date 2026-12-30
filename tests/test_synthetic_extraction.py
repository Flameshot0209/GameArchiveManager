"""Synthetic ZIP extraction tests, with disposable journals and directories."""
from dataclasses import replace
import json
from hashlib import sha256

import pytest

from game_archive_manager.library import synthetic_extraction as module
from game_archive_manager.library.synthetic_extraction import SyntheticExtraction
from game_archive_manager.library.cooperative_worker_gate import WorkerBusyError
from test_cooperative_worker_gate import gate, start, stop
from test_persistent_job_journal import journal, queue, bind, transition
from test_persistent_storage_reservations import store, release
from test_storage_reservation import demand
from test_zip_fixture import archive


PAYLOAD = archive([("first.bin", b"abc"), ("second.bin", b"defg"), ("empty.txt", b"")])


def ready_extract(journal, store, request=None):
    request = request or demand()
    queue(journal, request, kind="extract")
    return bind(journal, store, request)


def extraction(gate, payload=PAYLOAD, job="one"):
    return SyntheticExtraction(gate, job, payload, development_mode=True)


def folders(gate):
    return tuple(gate.store.path.parent.glob(module._PREFIX + "*"))


def test_review_and_successful_verified_publication(gate, journal, store):
    claim = ready_extract(journal, store)
    worker = extraction(gate)
    before = journal.history(), store.history()
    plan = worker.preview()
    assert (journal.history(), store.history()) == before and not folders(gate)
    assert plan.archive.expanded_bytes == 7
    progress = []

    def observe(p):
        assert journal.jobs[0].state == "started"
        assert p.ownership.attempt_id == journal.jobs[0].attempt_id
        progress.append((p.members_completed, p.bytes_completed))

    result = worker.confirm(plan, confirmed=True, on_progress=observe)
    assert result.outcome == "completed" and result.error is None
    assert result.members_completed == 3 and result.bytes_completed == 7
    assert progress == [(0, 0), (1, 3), (2, 7), (3, 7)]
    assert result.ownership.reservation_id == claim.reservation_id
    assert result.folder.parent == gate.store.path.parent
    assert {p.name for p in result.folder.iterdir()} == {
        "first.bin", "second.bin", "empty.txt", module._RECEIPT, module._INTENT}
    assert (result.folder / "first.bin").read_bytes() == b"abc"
    assert (result.folder / "second.bin").read_bytes() == b"defg"
    assert (result.folder / "empty.txt").read_bytes() == b""
    receipt = json.loads(result.receipt_path.read_bytes())
    assert receipt["archive_sha256"] == sha256(PAYLOAD).hexdigest()
    assert receipt["attempt_id"] == result.ownership.attempt_id
    assert [m["sha256"] for m in receipt["members"]] == [
        sha256(data).hexdigest() for data in (b"abc", b"defg", b"")]
    assert journal.jobs[0].state == "stopped"
    assert journal.jobs[0].outcome == "completed"
    assert store.outstanding == (claim,)
    assert [e.action for e in journal.history()] == ["queue", "bind", "start", "stop"]
    with pytest.raises(ValueError, match="issued"):
        worker.confirm(plan, confirmed=True)


@pytest.mark.parametrize("threshold", [0, 1, 2])
def test_cancel_retains_only_completed_members(gate, journal, store, threshold):
    claim = ready_extract(journal, store)
    worker = extraction(gate)
    result = worker.confirm(worker.preview(), confirmed=True,
                            should_cancel=lambda p: p.members_completed >= threshold)
    assert result.outcome == "cancelled" and result.receipt_path is None
    assert result.members_completed == threshold
    assert result.bytes_completed == [0, 3, 7][threshold]
    if threshold == 0:
        assert result.folder is None and not folders(gate)
    else:
        assert {p.name for p in result.folder.iterdir()} == set(
            ["first.bin", "second.bin"][:threshold]) | {module._INTENT}
    assert journal.jobs[0].outcome == "cancelled" and store.outstanding == (claim,)


def test_failure_retains_members_and_no_receipt(gate, journal, store):
    claim = ready_extract(journal, store)
    worker = extraction(gate)

    def fail(p):
        if p.members_completed:
            raise RuntimeError("fixture callback failure")

    result = worker.confirm(worker.preview(), confirmed=True, on_progress=fail)
    assert result.outcome == "failed" and "fixture callback failure" in result.error
    assert result.members_completed == 1 and result.receipt_path is None
    assert (result.folder / "first.bin").read_bytes() == b"abc"
    assert not (result.folder / module._RECEIPT).exists()
    assert journal.jobs[0].outcome == "failed" and store.outstanding == (claim,)


def test_invalid_cancel_result(gate, journal, store):
    ready_extract(journal, store)
    worker = extraction(gate)
    result = worker.confirm(worker.preview(), confirmed=True, should_cancel=lambda p: 1)
    assert result.outcome == "failed" and "explicit boolean" in result.error
    assert result.folder is None


@pytest.mark.parametrize("role", ["output", "scratch"])
def test_insufficient_role_budget_blocks_review(gate, journal, store, role):
    request = demand()
    request = replace(request, **{role: replace(getattr(request, role), bytes_required=1)})
    ready_extract(journal, store, request)
    with pytest.raises(ValueError, match=role + " byte budget"):
        extraction(gate).preview()
    assert journal.jobs[0].state == "reserved" and not folders(gate)


def test_wrong_job_kind_refused(gate, journal, store):
    queue(journal)
    bind(journal, store)
    with pytest.raises(ValueError, match="extraction job"):
        extraction(gate).preview()
    assert not folders(gate)


def test_release_invalidates_preview(gate, journal, store):
    claim = ready_extract(journal, store)
    worker = extraction(gate)
    plan = worker.preview()
    release(store, claim)
    with pytest.raises(ValueError, match="reservation"):
        worker.confirm(plan, confirmed=True)
    assert not folders(gate) and journal.jobs[0].state == "reserved"


def test_changed_history_requires_review(gate, journal, store):
    ready_extract(journal, store)
    worker = extraction(gate)
    plan = worker.preview()
    queue(journal, demand("another"))
    before = journal.history(), store.history()
    with pytest.raises(ValueError, match="evidence changed"):
        worker.confirm(plan, confirmed=True)
    assert not folders(gate) and (journal.history(), store.history()) == before
    assert {job.demand.job_id: job.state for job in journal.jobs} == {
        "another": "queued", "one": "reserved"}


def test_explicit_confirmation_and_gate_exclusion(gate, journal, store):
    ready_extract(journal, store)
    with pytest.raises(PermissionError):
        SyntheticExtraction(gate, "one", PAYLOAD)
    worker = extraction(gate)
    plan = worker.preview()
    with pytest.raises(PermissionError):
        worker.confirm(plan, confirmed=1)
    with pytest.raises(ValueError, match="issued"):
        worker.confirm(replace(plan), confirmed=True)
    with gate.hold():
        with pytest.raises(WorkerBusyError):
            worker.confirm(plan, confirmed=True)
    assert not folders(gate)
    assert worker.confirm(worker.preview(), confirmed=True).outcome == "completed"


def test_invalid_archive_never_starts(gate, journal, store):
    ready_extract(journal, store)
    with pytest.raises(ValueError, match="name"):
        extraction(gate, archive([("../escape", b"x")]))
    assert journal.jobs[0].state == "reserved" and not folders(gate)


def test_tampered_published_member_blocks_receipt(gate, journal, store):
    ready_extract(journal, store)
    worker = extraction(gate)

    def tamper(p):
        if p.members_completed == 1:
            (folders(gate)[0] / "first.bin").write_bytes(b"xxx")

    result = worker.confirm(worker.preview(), confirmed=True, on_progress=tamper)
    assert result.outcome == "failed" and "content changed" in result.error
    assert result.receipt_path is None
    assert not (result.folder / module._RECEIPT).exists()


def test_no_clobber_conflict_retains_existing_member(gate, journal, store):
    ready_extract(journal, store)
    worker = extraction(gate)

    def conflict(p):
        if p.members_completed == 1:
            (folders(gate)[0] / "second.bin").write_bytes(b"do not replace")

    result = worker.confirm(worker.preview(), confirmed=True, on_progress=conflict)
    assert result.outcome == "failed" and result.receipt_path is None
    assert (result.folder / "second.bin").read_bytes() == b"do not replace"


def test_publication_failure_retains_stage_and_claim(gate, journal, store, monkeypatch):
    claim = ready_extract(journal, store)
    worker = extraction(gate)

    def fail(*args):
        raise OSError("fixture hard-link failure")

    monkeypatch.setattr(module, "_publish", fail)
    result = worker.confirm(worker.preview(), confirmed=True)
    assert result.outcome == "failed" and result.receipt_path is None
    assert (result.folder / module._STAGE).read_bytes() == b"abc"
    assert store.outstanding == (claim,)


def test_interruption_retains_unresolved_attempt(gate, journal, store):
    claim = ready_extract(journal, store)
    worker = extraction(gate)

    def interrupt(p):
        if p.members_completed:
            raise KeyboardInterrupt()

    with pytest.raises(KeyboardInterrupt):
        worker.confirm(worker.preview(), confirmed=True, on_progress=interrupt)
    assert journal.jobs[0].state == "started"
    assert (folders(gate)[0] / "first.bin").read_bytes() == b"abc"
    assert store.outstanding == (claim,)
    assert not (folders(gate)[0] / module._RECEIPT).exists()
