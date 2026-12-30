"""Scheduler planning against real isolated fixture journals and claims."""
from contextlib import closing

import pytest

from game_archive_manager.library.cooperative_worker_gate import WorkerBusyError
from game_archive_manager.library.dual_engine_planner import (
    plan_dual_engine, revalidate_dual_engine_plan,
)
from test_cooperative_worker_gate import gate
from game_archive_manager.library.persistent_job_journal import PersistentJobJournal
from game_archive_manager.library.storage_reservation import ByteBudget, StorageDemand
from test_persistent_job_journal import journal, queue, transition, backup_paths
from test_persistent_storage_reservations import store, admit, release, backups, reopen
from test_storage_reservation import A, B, SA, SB


def request(jid, volume=A, *, input_volume=None):
    return StorageDemand(jid, ByteBudget(input_volume or volume, 0),
                         ByteBudget(volume, 10), ByteBudget(volume, 5))


def reserve(journal, store, req, kind, scopes):
    queue(journal, req, kind)
    token = admit(store, req, scopes=scopes).decision.reservation
    assert token is not None
    transition(journal, "bind", job=req.job_id, reservation_id=token.reservation_id)
    return token


def plan(journal):
    return plan_dual_engine(journal, development_mode=True)


def statuses(result):
    return {row.job.demand.job_id: row.status for row in result.rows}


def test_empty_and_explicit_opt_in(journal):
    assert plan(journal).rows == ()
    assert plan(journal).journal_revision == 0
    with pytest.raises(PermissionError):
        plan_dual_engine(journal, development_mode=1)
    with pytest.raises(ValueError):
        plan_dual_engine(object(), development_mode=True)


def test_two_disjoint_engines_exact_claims_and_no_writes(journal, store):
    a = reserve(journal, store, request("z"), "download", (SA,))
    b = reserve(journal, store, request("a", B), "extract", (SB,))
    before = (journal.store.path.read_bytes(), store.store.path.read_bytes(),
              backup_paths(journal), backups(store))
    result = plan(journal)
    assert [r.claim for r in result.proposed] == [a, b]
    assert [r.queue_revision for r in result.proposed] == [1, 3]
    assert (result.journal_revision, result.reservation_revision) == (4, 2)
    assert result.journal_id == journal.store.journal_id
    assert result.reservation_store_id == store.store.store_id
    assert not result.blockers
    assert before == (journal.store.path.read_bytes(), store.store.path.read_bytes(),
                      backup_paths(journal), backups(store))
    with closing(reopen(store)) as ledger, closing(PersistentJobJournal.open(
            journal.store, ledger, development_mode=True)) as opened:
        assert plan(opened) == result


@pytest.mark.parametrize("older_kind", ["download", "extract"])
def test_shared_volume_older_head_wins(journal, store, older_kind):
    other = "extract" if older_kind == "download" else "download"
    reserve(journal, store, request("z"), older_kind, (SA,))
    reserve(journal, store, request("a"), other, (SA,))
    assert statuses(plan(journal)) == {"z": "proposed", "a": "waiting_shared_volume"}


def test_zero_byte_input_volume_still_conflicts(journal, store):
    reserve(journal, store, request("download"), "download", (SA,))
    reserve(journal, store, request("extract", B, input_volume=A), "extract", (SB,))
    result = plan(journal)
    assert statuses(result) == {"download": "proposed", "extract": "waiting_shared_volume"}
    assert result.rows[1].volumes == (A, B)


def test_unreserved_head_not_bypassed_but_other_engine_can_plan(journal, store):
    queue(journal, request("first"), "download")
    reserve(journal, store, request("second"), "download", (SA,))
    reserve(journal, store, request("third", B), "extract", (SB,))
    assert statuses(plan(journal)) == {"first": "awaiting_reservation",
        "second": "waiting_fifo", "third": "proposed"}


def test_one_per_engine_even_on_disjoint_volumes(journal, store):
    reserve(journal, store, request("first"), "download", (SA,))
    reserve(journal, store, request("second", B), "download", (SB,))
    assert statuses(plan(journal)) == {"first": "proposed", "second": "waiting_fifo"}


@pytest.mark.parametrize("state", ["started", "stopped", "released"])
def test_unresolved_attempt_blocks_every_proposal(journal, store, state):
    token = reserve(journal, store, request("first"), "download", (SA,))
    reserve(journal, store, request("second", B), "extract", (SB,))
    transition(journal, "start", job="first")
    if state != "started":
        transition(journal, "stop", job="first", outcome="failed")
    if state == "released":
        release(store, token)
    result = plan(journal)
    assert not result.proposed and "unresolved_attempt:first" in result.blockers
    assert statuses(result)["second"] == "blocked_reconciliation"


def test_missing_and_unmatched_claims_fail_closed(journal, store):
    token = reserve(journal, store, request("first"), "download", (SA,))
    reserve(journal, store, request("second", B), "extract", (SB,))
    release(store, token)
    assert admit(store, request("orphan"), scopes=(SA,)).decision.admitted
    result = plan(journal)
    assert not result.proposed
    assert result.blockers == ("reservation_mismatch:first", "unmatched_claim:orphan")


def test_retry_joins_tail_and_cancelled_jobs_do_not_block(journal, store):
    token = reserve(journal, store, request("first"), "download", (SA,))
    reserve(journal, store, request("second"), "download", (SA,))
    transition(journal, "start", job="first")
    transition(journal, "stop", job="first", outcome="failed")
    release(store, token)
    transition(journal, "ack_release", job="first")
    transition(journal, "retry", job="first")
    queue(journal, request("cancelled", B), "extract")
    transition(journal, "cancel_queued", job="cancelled")
    reserve(journal, store, request("third", B), "extract", (SB,))
    assert statuses(plan(journal)) == {"second": "proposed", "first": "waiting_fifo",
        "cancelled": "terminal", "third": "proposed"}


def test_changed_history_between_reads_refuses_plan(journal, monkeypatch):
    original = journal._evidence
    calls = 0

    def changed():
        nonlocal calls
        calls += 1
        history, ledger = original()
        if calls == 2:
            return history, (*ledger, object())
        return history, ledger

    monkeypatch.setattr(journal, "_evidence", changed)
    with pytest.raises(ValueError, match="changed"):
        plan(journal)


def test_revalidation_disjoint_claims_without_writes(gate, journal, store):
    a = reserve(journal, store, request("download"), "download", (SA,))
    b = reserve(journal, store, request("extract", B), "extract", (SB,))
    reviewed = plan(journal)
    assert [row.claim for row in reviewed.proposed] == [a, b]
    before = (journal.store.path.read_bytes(), store.store.path.read_bytes(),
              backup_paths(journal), backups(store))
    assert revalidate_dual_engine_plan(gate, reviewed, development_mode=True) == reviewed
    assert before == (journal.store.path.read_bytes(), store.store.path.read_bytes(),
                      backup_paths(journal), backups(store))
    with gate.hold():
        pass


def test_revalidation_refuses_changed_plan(gate, journal, store):
    reserve(journal, store, request("download"), "download", (SA,))
    reviewed = plan(journal)
    queue(journal, request("extract", B), "extract")
    with pytest.raises(ValueError, match="changed"):
        revalidate_dual_engine_plan(gate, reviewed, development_mode=True)
    with gate.hold():
        pass


def test_revalidation_refuses_empty_plan(gate, journal):
    with pytest.raises(ValueError, match="eligible"):
        revalidate_dual_engine_plan(gate, plan(journal), development_mode=True)


def test_revalidation_requires_opt_in_and_excludes_held_gate(gate, journal, store):
    reserve(journal, store, request("download"), "download", (SA,))
    reviewed = plan(journal)
    with pytest.raises(PermissionError):
        revalidate_dual_engine_plan(gate, reviewed)
    with pytest.raises(PermissionError):
        revalidate_dual_engine_plan(gate, reviewed, development_mode=1)
    with gate.hold():
        with pytest.raises(WorkerBusyError):
            revalidate_dual_engine_plan(gate, reviewed, development_mode=True)
    assert revalidate_dual_engine_plan(gate, reviewed, development_mode=True) == reviewed


def test_reviewed_admission_retains_exclusive_gate(gate, journal, store):
    reserve(journal, store, request("first"), "download", (SA,))
    reserve(journal, store, request("second", B), "extract", (SB,))
    reviewed = plan(journal)
    with gate.hold() as session:
        before = journal.history(), store.history()
        with pytest.raises(PermissionError):
            session.start_reviewed(reviewed, "first", reason="Fixture", confirmed=1)
        with pytest.raises(ValueError, match="FIFO"):
            session.start_reviewed(reviewed, "second", reason="Fixture", confirmed=True)
        assert (journal.history(), store.history()) == before
        owner = session.start_reviewed(reviewed, "first", reason="Fixture", confirmed=True)
        assert session.verify_ownership(owner).demand.job_id == "first"
        with pytest.raises(WorkerBusyError):
            with gate.hold():
                pytest.fail("Second worker entered")
        with pytest.raises(RuntimeError, match="Current attempt"):
            session.start_reviewed(reviewed, "second", reason="Fixture", confirmed=True)
        session.stop(owner, outcome="completed", reason="Fixture stopped",
                     writes_stopped=True, confirmed=True)


def test_reviewed_admission_rejects_stale_plan_without_writes(gate, journal, store):
    reserve(journal, store, request("first"), "download", (SA,))
    reviewed = plan(journal)
    queue(journal, request("second", B), "extract")
    before = journal.history(), store.history()
    with gate.hold() as session:
        with pytest.raises(ValueError, match="changed"):
            session.start_reviewed(reviewed, "first", reason="Fixture", confirmed=True)
        assert (journal.history(), store.history()) == before
        owner = session.start_reviewed(plan(journal), "first", reason="Fixture", confirmed=True)
        session.stop(owner, outcome="completed", reason="Fixture stopped",
                     writes_stopped=True, confirmed=True)


@pytest.mark.parametrize("kind,other", [("download", "extract"), ("extract", "download")])
def test_engine_ownership_evidence_is_exact_and_read_only(gate, journal, store, kind, other):
    req = request("first", B, input_volume=A)
    reserve(journal, store, req, kind, (SB,))
    with gate.hold() as session:
        owner = session.start_reviewed(plan(journal), "first", reason="Fixture", confirmed=True)
        before = journal.history(), store.history()
        job, volumes = session.verify_engine_ownership(owner, kind=kind)
        assert job == session.verify_ownership(owner)
        assert job.kind == kind and volumes == (A, B)
        with pytest.raises(ValueError, match="different"):
            session.verify_engine_ownership(owner, kind=other)
        with pytest.raises(ValueError, match="kind"):
            session.verify_engine_ownership(owner, kind=True)
        assert (journal.history(), store.history()) == before
        with pytest.raises(WorkerBusyError):
            with gate.hold():
                pytest.fail("Independent worker admitted")
        session.stop(owner, outcome="completed", reason="Fixture stopped",
                     writes_stopped=True, confirmed=True)
        with pytest.raises(ValueError, match="ownership"):
            session.verify_engine_ownership(owner, kind=kind)
    with pytest.raises(RuntimeError, match="live worker session"):
        session.verify_engine_ownership(owner, kind=kind)


@pytest.mark.parametrize("shared", [False, True])
def test_review_disjoint_candidate_retains_exclusion(gate, journal, store, shared):
    reserve(journal, store, request("active"), "download", (SA,))
    reserve(journal, store, request("candidate", B, input_volume=A if shared else B),
            "extract", (SB,))
    with gate.hold() as session:
        owner = session.start_reviewed(plan(journal), "active", reason="Fixture", confirmed=True)
        before = journal.history(), store.history()
        if shared:
            with pytest.raises(ValueError, match="shares"):
                session.review_disjoint_candidate(owner, kind="download", candidate_id="candidate")
        else:
            row = session.review_disjoint_candidate(owner, kind="download", candidate_id="candidate")
            assert row.job.demand.job_id == "candidate"
            assert row.volumes == (B,) and row.claim is not None
        with pytest.raises(ValueError, match="FIFO"):
            session.review_disjoint_candidate(owner, kind="download", candidate_id="missing")
        assert (journal.history(), store.history()) == before
        with pytest.raises(WorkerBusyError):
            with gate.hold():
                pytest.fail("Review admitted a second worker")
        session.stop(owner, outcome="completed", reason="Fixture stopped",
                     writes_stopped=True, confirmed=True)


@pytest.mark.parametrize("change", ["queue", "claim"])
def test_disjoint_review_rejects_changed_snapshot(gate, journal, store, monkeypatch, change):
    reserve(journal, store, request("active"), "download", (SA,))
    reserve(journal, store, request("candidate", B), "extract", (SB,))
    with gate.hold() as session:
        owner = session.start_reviewed(plan(journal), "active", reason="Fixture", confirmed=True)
        original = type(session).verify_engine_ownership
        calls = 0

        def changed(self, ownership, *, kind):
            nonlocal calls
            result = original(self, ownership, kind=kind)
            calls += 1
            if calls == 2:
                if change == "queue":
                    queue(journal, request("later", B), "extract")
                else:
                    assert admit(store, request("orphan", B), scopes=(SB,)).decision.admitted
            return result

        with monkeypatch.context() as patch:
            patch.setattr(type(session), "verify_engine_ownership", changed)
            with pytest.raises(ValueError, match="scheduling evidence changed"):
                session.review_disjoint_candidate(owner, kind="download", candidate_id="candidate")
        assert session.verify_ownership(owner).demand.job_id == "active"
        with pytest.raises(WorkerBusyError):
            with gate.hold():
                pytest.fail("Second worker admitted")


@pytest.mark.parametrize("kind,other", [("download", "extract"), ("extract", "download")])
def test_engine_bound_reviewed_admission(gate, journal, store, kind, other):
    reserve(journal, store, request("first"), kind, (SA,))
    reserve(journal, store, request("second", B), other, (SB,))
    reviewed = plan(journal)
    with gate.hold() as session:
        before = journal.history(), store.history()
        with pytest.raises(ValueError, match="different worker engine"):
            session.start_engine_reviewed(reviewed, "first", kind=other,
                                          reason="Fixture", confirmed=True)
        with pytest.raises(ValueError, match="engine kind"):
            session.start_engine_reviewed(reviewed, "first", kind=True,
                                          reason="Fixture", confirmed=True)
        with pytest.raises(PermissionError):
            session.start_engine_reviewed(reviewed, "first", kind=kind,
                                          reason="Fixture", confirmed=1)
        with pytest.raises(ValueError, match="FIFO"):
            session.start_engine_reviewed(reviewed, "second", kind=other,
                                          reason="Fixture", confirmed=True)
        assert (journal.history(), store.history()) == before
        owner = session.start_engine_reviewed(reviewed, "first", kind=kind,
                                              reason="Fixture", confirmed=True)
        assert session.verify_engine_ownership(owner, kind=kind)[0].kind == kind
        with pytest.raises(WorkerBusyError):
            with gate.hold():
                pytest.fail("Second worker admitted")
        session.stop(owner, outcome="completed", reason="Fixture stopped",
                     writes_stopped=True, confirmed=True)
