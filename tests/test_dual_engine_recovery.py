"""Explicit synthetic interrupted-attempt recovery with independent engine locks."""
from uuid import uuid4

import pytest

from test_dual_engine_lifetime_gate import dual, reopen
from test_dual_engine_attempt_lifecycle import start, finish, reserve_pair
from game_archive_manager.library.cooperative_worker_gate import WorkerBusyError
from test_dual_engine_planner import plan, request, reserve
from test_persistent_job_journal import journal, queue, transition
from test_persistent_storage_reservations import store, release, admit
from test_storage_reservation import A, B, SA, SB


def recover(admission, journal, owner, **kwargs):
    options = dict(reason="Fixture independently stopped", writes_stopped=True,
                   confirmed=True)
    options.update(kwargs)
    return admission.recover_reviewed(plan(journal), owner.job_id, owner.attempt_id,
                                      owner.reservation_id, **options)


def settle(admission, token, *, released=False):
    if not released:
        admission.release_stopped(token, reason="Fixture joined",
                                  writes_stopped=True, confirmed=True)
    admission.acknowledge_release(token, reason="Fixture acknowledged", confirmed=True)


@pytest.mark.parametrize("first", ["download", "extract"])
def test_recover_one_orphan_while_other_engine_remains_live(dual, journal, store, first):
    a, b = reserve_pair(journal, store, first=first)
    other = "extract" if first == "download" else "download"
    with dual.hold_engine(other) as live:
        with dual.hold_engine(first) as gone:
            orphan = start(dual, gone, journal, "first")
            survivor = start(dual, live, journal, "second")
        before = journal.history(), store.history()
        with dual.hold_engine(first) as replacement, dual.admission(replacement) as admission:
            with pytest.raises(PermissionError, match="attestation"):
                recover(admission, journal, orphan, writes_stopped=False)
            assert (journal.history(), store.history()) == before
            with pytest.raises(ValueError, match="ownership"):
                admission.verify_ownership(orphan)
            token = recover(admission, journal, orphan)
            assert token == orphan and token is not orphan
            assert journal.jobs[0].outcome == "interrupted"
            assert store.outstanding == (a, b)
            with pytest.raises(ValueError, match="ownership"):
                admission.release_stopped(orphan, reason="Stale", writes_stopped=True,
                                          confirmed=True)
            settle(admission, token)
        assert store.outstanding == (b,)
        with dual.admission(live) as admission:
            assert admission.verify_ownership(survivor)[0].state == "started"
        finish(dual, live, survivor)
    assert not store.outstanding


def test_recover_both_orphan_attempts_after_reopen(dual, journal, store):
    reserve_pair(journal, store)
    with dual.hold_engine("download") as left, dual.hold_engine("extract") as right:
        one = start(dual, left, journal, "first")
        two = start(dual, right, journal, "second")
    reopened = reopen(dual, journal, store)
    for kind, old in (("download", one), ("extract", two)):
        with reopened.hold_engine(kind) as lease, reopened.admission(lease) as admission:
            token = recover(admission, journal, old)
            settle(admission, token)
    assert not store.outstanding
    assert all(j.state == "finished" and j.outcome == "interrupted" for j in journal.jobs)


@pytest.mark.parametrize("released", [False, True])
def test_recover_stopped_release_gap_without_duplicate_event(dual, journal, store, released):
    reserve_pair(journal, store)
    with dual.hold_engine("download") as left:
        owner = start(dual, left, journal, "first")
        with dual.admission(left) as admission:
            admission.stop(owner, outcome="completed", reason="Fixture stopped",
                           writes_stopped=True, confirmed=True)
            if released:
                admission.release_stopped(owner, reason="Fixture joined",
                                          writes_stopped=True, confirmed=True)
    before = journal.history(), store.history()
    with dual.hold_engine("download") as replacement, dual.admission(replacement) as a:
        token = recover(a, journal, owner)
        assert (journal.history(), store.history()) == before
        if released:
            with pytest.raises(ValueError, match="outstanding reservation"):
                a.release_stopped(token, reason="Duplicate", writes_stopped=True, confirmed=True)
        settle(a, token, released=released)
    assert journal.jobs[0].outcome == "completed"
    assert len(store.history()) == len(before[1]) + (0 if released else 1)
    assert len(store.outstanding) == 1


def test_recovery_rejects_wrong_identity_stale_review_and_live_token(dual, journal, store):
    reserve_pair(journal, store)
    with dual.hold_engine("download") as left, dual.admission(left) as a:
        owner = a.start_reviewed(plan(journal), "first", reason="Fixture", confirmed=True)
        with pytest.raises(RuntimeError, match="Current engine"):
            recover(a, journal, owner)
    reviewed = plan(journal)
    queue(journal, request("later", B), "extract")
    before = journal.history(), store.history()
    with dual.hold_engine("extract") as right, dual.admission(right) as a:
        with pytest.raises(ValueError, match="historical engine"):
            recover(a, journal, owner)
    with dual.hold_engine("download") as left, dual.admission(left) as a:
        for attempt, claim in ((str(uuid4()), owner.reservation_id),
                               (owner.attempt_id, str(uuid4()))):
            with pytest.raises(ValueError, match="historical engine"):
                a.recover_reviewed(plan(journal), owner.job_id, attempt, claim,
                                   reason="Fixture", writes_stopped=True, confirmed=True)
        with pytest.raises(ValueError, match="changed"):
            a.recover_reviewed(reviewed, owner.job_id, owner.attempt_id, owner.reservation_id,
                               reason="Fixture", writes_stopped=True, confirmed=True)
    assert (journal.history(), store.history()) == before


@pytest.mark.parametrize("mismatch", ["missing", "unmatched"])
def test_recovery_refuses_mismatched_reservation_evidence(dual, journal, store, mismatch):
    a, _ = reserve_pair(journal, store)
    with dual.hold_engine("download") as left:
        owner = start(dual, left, journal, "first")
    if mismatch == "missing":
        release(store, a)
    else:
        assert admit(store, request("orphan", B), scopes=(SB,)).decision.admitted
    before = journal.history(), store.history()
    with dual.hold_engine("download") as left, dual.admission(left) as admission:
        with pytest.raises(ValueError, match="reservation evidence"):
            recover(admission, journal, owner)
    assert (journal.history(), store.history()) == before


def test_recovery_backup_failure_preserves_started_record(dual, journal, store, monkeypatch):
    reserve_pair(journal, store)
    with dual.hold_engine("download") as left:
        owner = start(dual, left, journal, "first")
    def fail(*args):
        raise RuntimeError("fixture backup failure")
    before = journal.history(), store.history()
    with dual.hold_engine("download") as left, dual.admission(left) as a:
        with monkeypatch.context() as patch:
            patch.setattr(journal, "_backup", fail)
            with pytest.raises(RuntimeError, match="backup failure"):
                recover(a, journal, owner)
        assert (journal.history(), store.history()) == before
        token = recover(a, journal, owner)
        settle(a, token)


def test_live_engine_exclusion_prevents_recovery_from_other_handle(dual, journal, store):
    reserve_pair(journal, store)
    competing = reopen(dual, journal, store)
    with dual.hold_engine("download") as left:
        owner = start(dual, left, journal, "first")
        before = journal.history(), store.history()
        with pytest.raises(WorkerBusyError):
            with competing.hold_engine("download"):
                pytest.fail("Recovered a still-owned engine")
        assert (journal.history(), store.history()) == before
        with dual.admission(left) as a:
            assert a.verify_ownership(owner)[0].state == "started"
        finish(dual, left, owner)


def test_ambiguous_same_engine_historical_attempts_refused(dual, journal, store):
    reserve_pair(journal, store)
    reserve(journal, store, request("third"), "download", (SA,))
    with dual.hold_engine("download") as left:
        owner = start(dual, left, journal, "first")
    # Model historical evidence from a noncooperating legacy journal caller.
    # No actual worker is launched; admission must not guess which to recover.
    transition(journal, "start", job="third")
    before = journal.history(), store.history()
    with dual.hold_engine("download") as left, dual.admission(left) as a:
        with pytest.raises(ValueError, match="Ambiguous historical engine"):
            recover(a, journal, owner)
    assert (journal.history(), store.history()) == before


def test_recovery_rejects_changed_evidence_after_preview(dual, journal, store, monkeypatch):
    reserve_pair(journal, store)
    with dual.hold_engine("download") as left:
        owner = start(dual, left, journal, "first")
    original = journal.preview_transition

    def changed(*args, **kwargs):
        preview = original(*args, **kwargs)
        queue(journal, request("later", B), "extract")
        return preview

    before_claims = store.history()
    with dual.hold_engine("download") as left, dual.admission(left) as a:
        with monkeypatch.context() as patch:
            patch.setattr(journal, "preview_transition", changed)
            with pytest.raises(ValueError, match="changed before recovery"):
                recover(a, journal, owner)
        assert journal.jobs[0].state == "started"
        assert store.history() == before_claims
        token = recover(a, journal, owner)
        settle(a, token)
