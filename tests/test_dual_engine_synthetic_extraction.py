"""Generated ZIP and transfer overlap under independently owned synthetic jobs."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from game_archive_manager.library.synthetic_extraction import SyntheticExtraction
from game_archive_manager.library.synthetic_transfer import SyntheticTransfer
from game_archive_manager.library.storage_reservation import ByteBudget, StorageDemand
from test_dual_engine_lifetime_gate import dual, reopen
from test_dual_engine_attempt_lifecycle import start, finish
from test_dual_engine_synthetic_transfer import settle, PAYLOAD as DOWNLOAD_BYTES
from test_dual_engine_planner import plan, request, reserve
from test_persistent_job_journal import journal, queue
from test_persistent_storage_reservations import store
from test_storage_reservation import A, B, SA, SB
from test_synthetic_extraction import PAYLOAD as ZIP_BYTES


def prepare(dual, journal, store, *, shared=False, first="download", budget=10):
    d = StorageDemand("download", ByteBudget(A, len(DOWNLOAD_BYTES)),
                      ByteBudget(A, 0), ByteBudget(A, 0))
    x = StorageDemand("extract", ByteBudget(A if shared else B, 0),
                      ByteBudget(B, budget), ByteBudget(B, 10))
    if first == "download":
        dc = reserve(journal, store, d, "download", (SA,))
        xc = reserve(journal, store, x, "extract", (SB,))
    else:
        xc = reserve(journal, store, x, "extract", (SB,))
        dc = reserve(journal, store, d, "download", (SA,))
    dl = SyntheticTransfer.create_dual(dual, "download", DOWNLOAD_BYTES, development_mode=True)
    ex = SyntheticExtraction.create_dual(dual, "extract", ZIP_BYTES, development_mode=True)
    return dl, ex, dc, xc


@pytest.mark.parametrize("first", ["download", "extract"])
def test_both_real_fixture_writers_overlap_and_settle_independently(dual, journal, store, first):
    dl, ex, dc, xc = prepare(dual, journal, store, first=first)
    ready, proceed = Event(), Event()

    def pause(p):
        at_boundary = (p.bytes_written == 5 if first == "download"
                       else p.members_completed == 1)
        if at_boundary:
            ready.set()
            if not proceed.wait(30):
                raise RuntimeError("Fixture overlap timeout")

    def download(lease, callback=None):
        result = dl.run_dual(dual, lease, plan(journal), confirmed=True,
                             chunk_size=5, on_progress=callback)
        assert result.outcome == "completed", result.error
        settle(dual, lease, result.ownership)
        return result

    def extract(lease, callback=None):
        result = ex.confirm_dual(lease, ex.preview_dual(lease), confirmed=True,
                                 on_progress=callback)
        assert result.outcome == "completed", result.error
        settle(dual, lease, result.ownership)
        return result

    funcs = {"download": download, "extract": extract}
    other = "extract" if first == "download" else "download"
    def first_worker():
        with dual.hold_engine(first) as lease:
            return funcs[first](lease, pause)

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(first_worker)
        try:
            assert ready.wait(30)
            first_job = next(j for j in journal.jobs if j.kind == first)
            assert first_job.state == "started"
            with dual.hold_engine(other) as lease:
                def observe(p):
                    assert all(j.state == "started" for j in journal.jobs)
                second_result = funcs[other](lease, observe)
            assert store.outstanding == ((dc,) if first == "download" else (xc,))
        finally:
            proceed.set()
        first_result = future.result(timeout=30)
    result = first_result if first == "extract" else second_result
    assert dl.partial_path.read_bytes() == DOWNLOAD_BYTES
    assert (result.folder / "first.bin").read_bytes() == b"abc"
    assert (result.folder / "second.bin").read_bytes() == b"defg"
    assert result.receipt_path.is_file()
    assert not store.outstanding
    assert all(j.state == "finished" and j.outcome == "completed" for j in journal.jobs)


@pytest.mark.parametrize("mode", ["shared", "budget", "stale", "foreign", "unconfirmed"])
def test_extraction_refuses_without_output_or_start(dual, journal, store, mode):
    dl, ex, dc, xc = prepare(dual, journal, store, shared=mode == "shared",
                             budget=1 if mode == "budget" else 10)
    with dual.hold_engine("download") as left:
        owner = start(dual, left, journal, "download")
        other = reopen(dual, journal, store) if mode == "foreign" else dual
        with other.hold_engine("extract") as right:
            before = journal.history(), store.history()
            if mode in ("budget", "foreign"):
                with pytest.raises(ValueError):
                    ex.preview_dual(right)
            else:
                reviewed = ex.preview_dual(right)
                if mode == "stale":
                    queue(journal, request("later", B), "extract")
                    before = journal.history(), store.history()
                error = PermissionError if mode == "unconfirmed" else ValueError
                with pytest.raises(error):
                    ex.confirm_dual(right, reviewed, confirmed=mode != "unconfirmed")
            assert (journal.history(), store.history()) == before
            assert not tuple(dual.store.locks[0].path.parent.glob("gam-extraction-fixture-*"))
        finish(dual, left, owner)


def test_partial_extraction_does_not_stop_download(dual, journal, store):
    _, ex, dc, xc = prepare(dual, journal, store)
    with dual.hold_engine("download") as left, dual.hold_engine("extract") as right:
        owner = start(dual, left, journal, "download")
        result = ex.confirm_dual(right, ex.preview_dual(right), confirmed=True,
                                 should_cancel=lambda p: p.members_completed == 1)
        assert result.outcome == "cancelled"
        assert (result.folder / "first.bin").read_bytes() == b"abc"
        assert result.receipt_path is None
        assert store.outstanding == (dc, xc)
        settle(dual, right, result.ownership)
        assert store.outstanding == (dc,)
        with dual.admission(left) as a:
            assert a.verify_ownership(owner)[0].state == "started"
        finish(dual, left, owner)


def test_legacy_api_refuses_dual_gate(dual):
    with pytest.raises(ValueError, match="cooperative worker gate"):
        SyntheticExtraction(dual, "extract", ZIP_BYTES, development_mode=True)
    with pytest.raises(PermissionError):
        SyntheticExtraction.create_dual(dual, "extract", ZIP_BYTES)
    worker = SyntheticExtraction.create_dual(dual, "extract", ZIP_BYTES, development_mode=True)
    with pytest.raises(ValueError, match="cooperative worker gate"):
        worker.preview()


def test_interrupted_extraction_preserves_member_and_other_claim(dual, journal, store):
    _, ex, dc, xc = prepare(dual, journal, store)
    with dual.hold_engine("download") as left:
        other = start(dual, left, journal, "download")

        def interrupt(p):
            if p.members_completed == 1:
                raise KeyboardInterrupt("Fixture extraction interrupted")

        with dual.hold_engine("extract") as right:
            with pytest.raises(KeyboardInterrupt, match="Fixture extraction interrupted"):
                ex.confirm_dual(right, ex.preview_dual(right), confirmed=True,
                                on_progress=interrupt)
        record = next(j for j in journal.jobs if j.kind == "extract")
        assert record.state == "started"
        folder = dual.store.locks[0].path.parent / (
            "gam-extraction-fixture-" + record.attempt_id)
        assert (folder / "first.bin").read_bytes() == b"abc"
        assert not (folder / ".extraction.receipt.json").exists()
        assert store.outstanding == (dc, xc)
        with dual.hold_engine("extract") as replacement:
            with dual.admission(replacement) as a:
                before = journal.history(), store.history()
                with pytest.raises(PermissionError):
                    a.recover_reviewed(plan(journal), "extract", record.attempt_id,
                                       xc.reservation_id, reason="No stopped proof",
                                       writes_stopped=False, confirmed=True)
                assert (journal.history(), store.history()) == before
                recovered = a.recover_reviewed(plan(journal), "extract", record.attempt_id,
                                xc.reservation_id, reason="Fixture writer joined",
                                writes_stopped=True, confirmed=True)
            settle(dual, replacement, recovered)
        assert store.outstanding == (dc,)
        assert (folder / "first.bin").read_bytes() == b"abc"
        with dual.admission(left) as a:
            assert a.verify_ownership(other)[0].state == "started"
        finish(dual, left, other)


def test_failed_extraction_stop_preserves_unresolved_completion_evidence(dual, journal, store,
                                                                       monkeypatch):
    _, ex, dc, xc = prepare(dual, journal, store)
    with dual.hold_engine("download") as left, dual.hold_engine("extract") as right:
        other = start(dual, left, journal, "download")
        original = journal.confirm

        def fail_stop(preview, **kwargs):
            if preview.event.action == "stop":
                raise RuntimeError("Fixture extraction stop commit failed")
            return original(preview, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(journal, "confirm", fail_stop)
            with pytest.raises(RuntimeError, match="Fixture extraction stop commit failed"):
                ex.confirm_dual(right, ex.preview_dual(right), confirmed=True)
        record = next(j for j in journal.jobs if j.kind == "extract")
        assert record.state == "started"
        folder = dual.store.locks[0].path.parent / (
            "gam-extraction-fixture-" + record.attempt_id)
        assert (folder / "first.bin").read_bytes() == b"abc"
        assert (folder / "second.bin").read_bytes() == b"defg"
        assert (folder / ".extraction.receipt.json").is_file()
        assert store.outstanding == (dc, xc)
        # Files and receipt do not constitute a durable completed attempt.
        with dual.admission(left) as a:
            assert a.verify_ownership(other)[0].state == "started"
