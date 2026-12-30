"""Synthetic durable dual-engine attempts; no file workers are launched."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event

import pytest

from game_archive_manager.library.cooperative_worker_gate import WorkerBusyError
from test_dual_engine_lifetime_gate import dual, reopen
from test_dual_engine_planner import plan, request, reserve
from test_persistent_job_journal import journal, queue
from test_persistent_storage_reservations import store
from test_storage_reservation import A, B, SA, SB


def start(gate, lease, journal, job_id):
    with gate.admission(lease) as a:
        return a.start_reviewed(plan(journal), job_id, reason="Fixture start", confirmed=True)


def finish(gate, lease, owner):
    with gate.admission(lease) as a:
        a.stop(owner, outcome="completed", reason="Fixture stopped",
               writes_stopped=True, confirmed=True)
    with gate.admission(lease) as a:
        a.release_stopped(owner, reason="Fixture joined", writes_stopped=True, confirmed=True)
    with gate.admission(lease) as a:
        a.acknowledge_release(owner, reason="Fixture released", confirmed=True)


def reserve_pair(journal, store, *, shared=False, first="download"):
    other = "extract" if first == "download" else "download"
    a = reserve(journal, store, request("first"), first, (SA,))
    b = reserve(journal, store, request("second", B, input_volume=A if shared else B),
                other, (SB,))
    return a, b


@pytest.mark.parametrize("first", ["download", "extract"])
def test_two_durable_disjoint_attempts_and_independent_completion(dual, journal, store, first):
    a, b = reserve_pair(journal, store, first=first)
    other = "extract" if first == "download" else "download"
    with dual.hold_engine(first) as left, dual.hold_engine(other) as right:
        one = start(dual, left, journal, "first")
        two = start(dual, right, journal, "second")
        assert one.attempt_id != two.attempt_id
        assert {j.state for j in journal.jobs} == {"started"}
        with dual.admission(left) as admission:
            assert admission.verify_ownership(one)[1] == (A,)
            with pytest.raises(ValueError, match="ownership"):
                admission.verify_ownership(two)
        with dual.admission(right) as admission:
            assert admission.verify_ownership(two)[1] == (B,)
            with pytest.raises(ValueError, match="ownership"):
                admission.stop(replace(two), outcome="completed", reason="Forgery",
                               writes_stopped=True, confirmed=True)
        finish(dual, left, one)
        assert store.outstanding == (b,)
        assert [j.state for j in journal.jobs] == ["finished", "started"]
        with dual.admission(right) as admission:
            assert admission.verify_ownership(two)[0].attempt_id == two.attempt_id
        finish(dual, right, two)
        assert not store.outstanding
        assert all(j.state == "finished" for j in journal.jobs)


def test_opposite_thread_lifetime_can_start_and_finish(dual, journal, store):
    reserve_pair(journal, store)
    ready, proceed = Event(), Event()

    def opposite():
        with dual.hold_engine("extract") as lease:
            owner = start(dual, lease, journal, "second")
            ready.set()
            if not proceed.wait(10):
                raise RuntimeError("Fixture synchronization failed")
            finish(dual, lease, owner)
            return owner

    with dual.hold_engine("download") as lease, ThreadPoolExecutor(max_workers=1) as pool:
        owner = start(dual, lease, journal, "first")
        future = pool.submit(opposite)
        try:
            assert ready.wait(10)
            assert all(j.state == "started" for j in journal.jobs)
            finish(dual, lease, owner)
        finally:
            proceed.set()
        assert future.result(timeout=10).job_id == "second"
    assert not store.outstanding


def test_zero_byte_input_role_conflict_and_no_writes(dual, journal, store):
    reserve_pair(journal, store, shared=True)
    with dual.hold_engine("download") as left, dual.hold_engine("extract") as right:
        one = start(dual, left, journal, "first")
        before = journal.history(), store.history()
        with dual.admission(right) as a:
            with pytest.raises(ValueError, match="shares"):
                a.start_reviewed(plan(journal), "second", reason="Fixture", confirmed=True)
        assert (journal.history(), store.history()) == before
        finish(dual, left, one)
        two = start(dual, right, journal, "second")
        finish(dual, right, two)


@pytest.mark.parametrize("orphan", [False, True])
def test_foreign_handle_or_orphan_is_not_live_proof(dual, journal, store, orphan):
    reserve_pair(journal, store)
    other = reopen(dual, journal, store)
    with dual.hold_engine("download") as left:
        start(dual, left, journal, "first")
        if not orphan:
            before = journal.history(), store.history()
            with other.hold_engine("extract") as right, other.admission(right) as a:
                with pytest.raises(ValueError, match="live opposite"):
                    a.start_reviewed(plan(journal), "second", reason="Fixture", confirmed=True)
            assert (journal.history(), store.history()) == before
    before = journal.history(), store.history()
    with dual.hold_engine("download"), dual.hold_engine("extract") as right:
        with dual.admission(right) as a:
            with pytest.raises(ValueError, match="live opposite"):
                a.start_reviewed(plan(journal), "second", reason="Fixture", confirmed=True)
    assert (journal.history(), store.history()) == before


def test_fifo_stale_and_confirmation_refusals(dual, journal, store):
    reserve_pair(journal, store)
    reviewed = plan(journal)
    queue(journal, request("later", B), "extract")
    before = journal.history(), store.history()
    with dual.hold_engine("extract") as right, dual.admission(right) as a:
        with pytest.raises(PermissionError):
            a.start_reviewed(plan(journal), "second", reason="Fixture", confirmed=1)
        with pytest.raises(ValueError, match="changed"):
            a.start_reviewed(reviewed, "second", reason="Fixture", confirmed=True)
        with pytest.raises(ValueError, match="FIFO"):
            a.start_reviewed(plan(journal), "second", reason="Fixture", confirmed=True)
        with pytest.raises(ValueError, match="this engine"):
            a.start_reviewed(plan(journal), "first", reason="Fixture", confirmed=True)
    assert (journal.history(), store.history()) == before


def test_stopped_claim_retained_and_ack_requires_release(dual, journal, store):
    token, _ = reserve_pair(journal, store)
    with dual.hold_engine("download") as left, dual.hold_engine("extract") as right:
        one = start(dual, left, journal, "first")
        with dual.admission(left) as a:
            with pytest.raises(PermissionError):
                a.stop(one, outcome="completed", reason="Fixture", writes_stopped=1, confirmed=True)
            a.stop(one, outcome="completed", reason="Fixture", writes_stopped=True, confirmed=True)
            assert token in store.outstanding
            with pytest.raises(ValueError, match="recorded reservation release"):
                a.acknowledge_release(one, reason="Fixture", confirmed=True)
            with pytest.raises(PermissionError):
                a.release_stopped(one, reason="Fixture", writes_stopped=True, confirmed=1)
        with dual.admission(right) as a:
            with pytest.raises(ValueError, match="live opposite"):
                a.start_reviewed(plan(journal), "second", reason="Fixture", confirmed=True)
        with dual.admission(left) as a:
            a.release_stopped(one, reason="Fixture", writes_stopped=True, confirmed=True)
        # Re-enter admission after the separate ledger write, without release twice.
        with dual.admission(left) as a:
            before = store.history()
            with pytest.raises(ValueError, match="outstanding reservation"):
                a.release_stopped(one, reason="Fixture", writes_stopped=True, confirmed=True)
            a.acknowledge_release(one, reason="Fixture", confirmed=True)
            assert store.history() == before
        finish(dual, right, start(dual, right, journal, "second"))


def test_failed_start_and_stop_do_not_change_live_token(dual, journal, store, monkeypatch):
    reserve_pair(journal, store)
    original = journal._backup

    def fail(*args):
        raise RuntimeError("fixture backup failure")

    with dual.hold_engine("download") as lease, dual.admission(lease) as a:
        monkeypatch.setattr(journal, "_backup", fail)
        with pytest.raises(RuntimeError, match="backup failure"):
            a.start_reviewed(plan(journal), "first", reason="Fixture", confirmed=True)
        assert journal.jobs[0].state == "reserved"
        monkeypatch.setattr(journal, "_backup", original)
        owner = a.start_reviewed(plan(journal), "first", reason="Fixture", confirmed=True)
        monkeypatch.setattr(journal, "_backup", fail)
        with pytest.raises(RuntimeError, match="backup failure"):
            a.stop(owner, outcome="completed", reason="Fixture", writes_stopped=True, confirmed=True)
        assert a.verify_ownership(owner)[0].state == "started"
        monkeypatch.setattr(journal, "_backup", original)
        a.stop(owner, outcome="completed", reason="Fixture", writes_stopped=True, confirmed=True)
        a.release_stopped(owner, reason="Fixture", writes_stopped=True, confirmed=True)
        a.acknowledge_release(owner, reason="Fixture", confirmed=True)


def test_engine_reuse_while_opposite_attempt_remains_active(dual, journal, store):
    reserve_pair(journal, store)
    third = reserve(journal, store, request("third"), "download", (SA,))
    with dual.hold_engine("download") as left, dual.hold_engine("extract") as right:
        one = start(dual, left, journal, "first")
        two = start(dual, right, journal, "second")
        finish(dual, left, one)
        three = start(dual, left, journal, "third")
        assert three.attempt_id != one.attempt_id
        with dual.admission(left) as a:
            with pytest.raises(ValueError, match="ownership"):
                a.verify_ownership(one)
            assert a.verify_ownership(three)[0].reservation_id == third.reservation_id
        with dual.admission(right) as a:
            assert a.verify_ownership(two)[0].state == "started"
        finish(dual, right, two)
        assert store.outstanding == (third,)
        finish(dual, left, three)
    assert not store.outstanding
    assert all(job.state == "finished" for job in journal.jobs)


def test_admission_refuses_mutated_preview_before_start(dual, journal, store, monkeypatch):
    reserve_pair(journal, store)
    original = journal.preview_transition
    def changed(*args, **kwargs):
        preview = original(*args, **kwargs)
        queue(journal, request("new-queued", B), "extract")
        return preview
    with dual.hold_engine("download") as left, dual.admission(left) as a:
        monkeypatch.setattr(journal, "preview_transition", changed)
        with pytest.raises(ValueError, match="changed before admission"):
            a.start_reviewed(plan(journal), "first", reason="Fixture", confirmed=True)
    assert not any(event.action == "start" for event in journal.history())
    assert len(store.outstanding) == 2
