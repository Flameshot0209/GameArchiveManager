"""Read-only historical integrity inspection with dual lifetime exclusions."""
from dataclasses import replace
from uuid import uuid4

import pytest

from game_archive_manager.library import extraction_recovery as recovery
from game_archive_manager.library.cooperative_worker_gate import WorkerBusyError
from test_dual_engine_lifetime_gate import dual, reopen
from test_dual_engine_synthetic_extraction import prepare, ZIP_BYTES
from test_dual_engine_synthetic_transfer import settle
from test_dual_engine_planner import request
from test_persistent_job_journal import journal, queue
from test_persistent_storage_reservations import store
from test_storage_reservation import B


def inspect(gate, owner, payload=ZIP_BYTES):
    return recovery.inspect_dual_extraction(gate, owner, payload, development_mode=True)


def completed(dual, journal, store, *, release=False):
    _, ex, dc, xc = prepare(dual, journal, store, first="extract")
    with dual.hold_engine("extract") as lease:
        result = ex.confirm_dual(lease, ex.preview_dual(lease), confirmed=True)
        assert result.outcome == "completed", result.error
        if release:
            settle(dual, lease, result.ownership)
    return result, dc, xc


@pytest.mark.parametrize("release", [False, True])
def test_exact_read_only_inspection_after_reopen(dual, journal, store, release):
    result, dc, xc = completed(dual, journal, store, release=release)
    other = reopen(dual, journal, store)
    before = journal.history(), store.history()
    files = {p.name: (p.stat().st_ino, p.read_bytes()) for p in result.folder.iterdir()}
    report = inspect(other, result.ownership)
    assert report.status == "validated_complete", report
    assert report.outcome == "completed" and report.folder == result.folder
    assert report.member_count == 3 and report.byte_count == 7
    assert report.archive_sha256 == recovery._digest(ZIP_BYTES)
    assert (journal.history(), store.history()) == before
    assert set(store.outstanding) == ({dc} if release else {dc, xc})
    assert {p.name: (p.stat().st_ino, p.read_bytes())
            for p in result.folder.iterdir()} == files


@pytest.mark.parametrize("change", ["member", "receipt", "extra", "replacement"])
def test_conflicting_artifacts_are_not_certified(dual, journal, store, change):
    result, dc, xc = completed(dual, journal, store)
    member = result.folder / "first.bin"
    if change == "member":
        member.write_bytes(b"xyz")
    elif change == "receipt":
        result.receipt_path.write_bytes(b"{}")
    elif change == "extra":
        (result.folder / "unknown.bin").write_bytes(b"x")
    else:
        member.rename(result.folder.parent / "preserved-member")
        member.write_bytes(b"abc")
    before = journal.history(), store.history()
    report = inspect(dual, result.ownership)
    assert report.status == "review_required" and report.reason
    assert report.outcome == "completed" and report.archive_sha256 is None
    assert (journal.history(), store.history()) == before
    assert set(store.outstanding) == {dc, xc}


@pytest.mark.parametrize("kind", ["download", "extract"])
def test_busy_engine_refuses_read_only_inspection(dual, journal, store, kind):
    result, dc, xc = completed(dual, journal, store)
    before = journal.history(), store.history()
    other = reopen(dual, journal, store)
    with dual.hold_engine(kind):
        with pytest.raises(WorkerBusyError):
            inspect(other, result.ownership)
    assert (journal.history(), store.history()) == before
    assert inspect(other, result.ownership).status == "validated_complete"


@pytest.mark.parametrize("outcome", ["cancelled", "interrupted"])
def test_incomplete_attempt_not_promoted(dual, journal, store, outcome):
    _, ex, dc, xc = prepare(dual, journal, store, first="extract")
    owners = []
    def interrupt(p):
        owners.append(p.ownership)
        if p.members_completed == 1:
            raise KeyboardInterrupt("fixture interruption")
    with dual.hold_engine("extract") as lease:
        preview = ex.preview_dual(lease)
        if outcome == "cancelled":
            result = ex.confirm_dual(lease, preview, confirmed=True,
                                     should_cancel=lambda p: p.members_completed == 1)
            owner = result.ownership
        else:
            with pytest.raises(KeyboardInterrupt):
                ex.confirm_dual(lease, preview, confirmed=True, on_progress=interrupt)
            owner = owners[-1]
    before = journal.history(), store.history()
    report = inspect(dual, owner)
    assert report.status == "review_required"
    assert report.outcome == ("cancelled" if outcome == "cancelled" else None)
    assert (report.folder / "first.bin").read_bytes() == b"abc"
    assert (journal.history(), store.history()) == before
    assert set(store.outstanding) == {dc, xc}


def test_exact_owner_permission_and_legacy_boundary(dual, journal, store):
    result, _, _ = completed(dual, journal, store)
    before = journal.history(), store.history()
    with pytest.raises(PermissionError):
        recovery.inspect_dual_extraction(dual, result.ownership, ZIP_BYTES)
    with pytest.raises(ValueError, match="cooperative"):
        recovery.inspect_extraction(dual, result.ownership, ZIP_BYTES, development_mode=True)
    with pytest.raises(ValueError, match="historical extraction"):
        inspect(dual, replace(result.ownership, attempt_id=str(uuid4())))
    assert (journal.history(), store.history()) == before


def test_intervening_history_change_requires_new_review(dual, journal, store, monkeypatch):
    result, dc, xc = completed(dual, journal, store)
    original = recovery._verified_reason
    def changed(*args, **kwargs):
        seal = original(*args, **kwargs)
        queue(journal, request("later", B), "extract")
        return seal
    monkeypatch.setattr(recovery, "_verified_reason", changed)
    report = inspect(dual, result.ownership)
    assert report.status == "review_required" and "history changed" in report.reason
    assert set(store.outstanding) == {dc, xc}
