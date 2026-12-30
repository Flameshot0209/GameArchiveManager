"""Generated-byte transfer under independent engine ownership; no real sources."""
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from game_archive_manager.library.synthetic_transfer import SyntheticTransfer
from game_archive_manager.library.storage_reservation import ByteBudget, StorageDemand
from test_dual_engine_lifetime_gate import dual, reopen
from test_dual_engine_attempt_lifecycle import start, finish
from test_dual_engine_planner import plan, request, reserve
from test_persistent_job_journal import journal, queue
from test_persistent_storage_reservations import store
from test_storage_reservation import A, B, SA, SB

PAYLOAD = b"synthetic fixture bytes"


def prepare(dual, journal, store, *, shared=False, budget=len(PAYLOAD)):
    extract = reserve(journal, store, request("extract", A), "extract", (SA,))
    transfer = reserve(journal, store, StorageDemand("transfer",
                       ByteBudget(B, budget), ByteBudget(B, 0),
                       ByteBudget(A if shared else B, 0)), "download", (SB,))
    fixture = SyntheticTransfer.create_dual(dual, "transfer", PAYLOAD,
                                             development_mode=True)
    return fixture, extract, transfer


def settle(gate, lease, owner):
    with gate.admission(lease) as a:
        a.release_stopped(owner, reason="Fixture writer joined", writes_stopped=True,
                          confirmed=True)
        a.acknowledge_release(owner, reason="Fixture acknowledged", confirmed=True)


def test_real_fixture_bytes_while_other_engine_owned(dual, journal, store):
    worker, extract, claim = prepare(dual, journal, store)
    ready, proceed = Event(), Event()

    def transfer():
        with dual.hold_engine("download") as lease:
            def progress(p):
                if p.bytes_written == 5:
                    ready.set()
                    if not proceed.wait(15):
                        raise RuntimeError("Fixture synchronization timeout")
            result = worker.run_dual(dual, lease, plan(journal), confirmed=True,
                                     chunk_size=5, on_progress=progress)
            assert result.outcome == "completed", result.error
            assert claim in store.outstanding
            settle(dual, lease, result.ownership)
            return result

    with dual.hold_engine("extract") as left, ThreadPoolExecutor(max_workers=1) as pool:
        owner = start(dual, left, journal, "extract")
        future = pool.submit(transfer)
        try:
            assert ready.wait(15)
            assert worker.partial_path.read_bytes() == PAYLOAD[:5]
            assert {job.state for job in journal.jobs} == {"started"}
            assert extract in store.outstanding and claim in store.outstanding
            # Shared admission is free while synchronous transfer I/O is paused.
            with dual.admission(left) as a:
                assert a.verify_ownership(owner)[0].state == "started"
            finish(dual, left, owner)
            assert store.outstanding == (claim,)
        finally:
            proceed.set()
        result = future.result(timeout=15)
    assert result.partial_path.read_bytes() == PAYLOAD
    assert not store.outstanding


@pytest.mark.parametrize("mode", ["cancel", "callback_failure"])
def test_partial_output_and_independent_claim_retention(dual, journal, store, mode):
    worker, extract, claim = prepare(dual, journal, store)
    with dual.hold_engine("extract") as left, dual.hold_engine("download") as right:
        other = start(dual, left, journal, "extract")
        def progress(p):
            if mode == "callback_failure" and p.bytes_written >= 5:
                raise RuntimeError("Fixture progress failure")
        result = worker.run_dual(dual, right, plan(journal), confirmed=True, chunk_size=5,
                                 on_progress=progress,
                                 should_cancel=lambda p: mode == "cancel" and p.bytes_written >= 5)
        assert result.outcome == ("cancelled" if mode == "cancel" else "failed")
        assert result.partial_path.read_bytes() == PAYLOAD[:5]
        assert store.outstanding == (extract, claim)
        settle(dual, right, result.ownership)
        assert store.outstanding == (extract,)
        finish(dual, left, other)


@pytest.mark.parametrize("mode", ["shared", "budget", "stale", "foreign", "unconfirmed"])
def test_refusal_precedes_start_or_output(dual, journal, store, mode):
    worker, _, _ = prepare(dual, journal, store, shared=mode == "shared",
                            budget=1 if mode == "budget" else len(PAYLOAD))
    other = reopen(dual, journal, store) if mode == "foreign" else dual
    with dual.hold_engine("extract") as left:
        owner = start(dual, left, journal, "extract")
        reviewed = plan(journal)
        if mode == "stale":
            queue(journal, request("later", B), "download")
        before = journal.history(), store.history()
        with other.hold_engine("download") as right:
            error = PermissionError if mode == "unconfirmed" else ValueError
            with pytest.raises(error):
                worker.run_dual(dual, right, reviewed, confirmed=mode != "unconfirmed")
        assert not worker.partial_path.exists()
        assert (journal.history(), store.history()) == before
        finish(dual, left, owner)


def test_legacy_entrypoint_does_not_accept_dual_gate(dual):
    with pytest.raises(ValueError, match="cooperative worker gate"):
        SyntheticTransfer.create(dual, "transfer", PAYLOAD, development_mode=True)
    with pytest.raises(PermissionError):
        SyntheticTransfer.create_dual(dual, "transfer", PAYLOAD)
    worker = SyntheticTransfer.create_dual(dual, "transfer", PAYLOAD,
                                            development_mode=True)
    with pytest.raises(ValueError, match="cooperative worker gate"):
        worker.run(dual, confirmed=True)


def test_interrupted_real_fixture_retained_then_explicitly_recovered(dual, journal, store):
    worker, extract, claim = prepare(dual, journal, store)
    with dual.hold_engine("extract") as left:
        other = start(dual, left, journal, "extract")

        def interrupt(p):
            if p.bytes_written == 5:
                raise KeyboardInterrupt("Fixture writer interrupted")

        with dual.hold_engine("download") as right:
            with pytest.raises(KeyboardInterrupt, match="Fixture writer interrupted"):
                worker.run_dual(dual, right, plan(journal), confirmed=True,
                                chunk_size=5, on_progress=interrupt)
        assert worker.partial_path.read_bytes() == PAYLOAD[:5]
        assert store.outstanding == (extract, claim)
        record = next(j for j in journal.jobs if j.demand.job_id == "transfer")
        assert record.state == "started"
        with dual.hold_engine("download") as replacement:
            with dual.admission(replacement) as a:
                before = journal.history(), store.history()
                with pytest.raises(PermissionError):
                    a.recover_reviewed(plan(journal), "transfer", record.attempt_id,
                                       claim.reservation_id, reason="No attestation",
                                       writes_stopped=False, confirmed=True)
                assert (journal.history(), store.history()) == before
                owner = a.recover_reviewed(plan(journal), "transfer", record.attempt_id,
                                           claim.reservation_id, reason="Fixture writer joined",
                                           writes_stopped=True, confirmed=True)
            assert store.outstanding == (extract, claim)
            settle(dual, replacement, owner)
        assert store.outstanding == (extract,)
        assert worker.partial_path.read_bytes() == PAYLOAD[:5]
        with dual.admission(left) as a:
            assert a.verify_ownership(other)[0].state == "started"
        finish(dual, left, other)


def test_stop_commit_failure_retains_bytes_and_started_claim(dual, journal, store, monkeypatch):
    worker, extract, claim = prepare(dual, journal, store)
    with dual.hold_engine("extract") as left, dual.hold_engine("download") as right:
        other = start(dual, left, journal, "extract")
        original = journal.confirm

        def fail_stop(preview, **kwargs):
            if preview.event.action == "stop":
                raise RuntimeError("Fixture stop commit failed")
            return original(preview, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(journal, "confirm", fail_stop)
            with pytest.raises(RuntimeError, match="Fixture stop commit failed"):
                worker.run_dual(dual, right, plan(journal), confirmed=True)
        assert worker.partial_path.read_bytes() == PAYLOAD
        assert store.outstanding == (extract, claim)
        assert all(j.state == "started" for j in journal.jobs)
        with dual.admission(left) as a:
            assert a.verify_ownership(other)[0].state == "started"
        # No automatic stop, release, retry, or file deletion after failure.
