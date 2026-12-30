"""Job evidence reconciliation on disposable durable reservation stores."""
from contextlib import closing
from dataclasses import replace
import sqlite3
from uuid import uuid4

import pytest

from game_archive_manager.library.reservation_reconciliation import JobEvidence, JobSnapshot
from test_persistent_storage_reservations import store, admit, reopen, backups
from test_storage_reservation import demand


def evidence(token, state="stopped"):
    return JobEvidence(token.demand, token.reservation_id, state)


def snapshot(store, *jobs, complete=True, revision=7):
    return JobSnapshot(store.store.store_id, store.store.scope, revision, complete, jobs)


def preview(store, token, current):
    return store.preview_reconciled_release(current, token.reservation_id, reason="Fixture worker joined")


def confirm(store, plan, current):
    return store.confirm_reconciled_release(plan, current_snapshot=current,
                                            writes_stopped=True, confirmed=True)


@pytest.mark.parametrize("state", ["running", "pending", "unknown", "stopped"])
def test_matching_states_are_read_only_and_only_stopped_is_reviewable(store, state):
    token = admit(store).decision.reservation
    current = snapshot(store, evidence(token, state))
    before, saved = store.store.path.read_bytes(), backups(store)
    report = store.reconcile_jobs(current)
    assert report.snapshot == current and report.history_revision == 1
    row, = report.rows
    assert (row.job_id, row.reservation, row.job, row.status) == (
        token.demand.job_id, token, current.jobs[0], "matched_" + state)
    assert row.release_review_available is (state == "stopped")
    if state == "stopped":
        assert preview(store, token, current).reservation == token
    else:
        with pytest.raises(ValueError, match="matched-stopped"):
            preview(store, token, current)
    assert store.store.path.read_bytes() == before and backups(store) == saved


@pytest.mark.parametrize("complete,expected", [(True, "orphan_claim"), (False, "job_evidence_unavailable")])
def test_absent_job_is_never_release_evidence_after_restart(store, complete, expected):
    token = admit(store).decision.reservation
    with closing(reopen(store)) as opened:
        current = snapshot(opened, complete=complete)
        row, = opened.reconcile_jobs(current).rows
        assert row.status == expected and not row.release_review_available
        with pytest.raises(ValueError, match="matched-stopped"):
            preview(opened, token, current)
        assert opened.outstanding == (token,)


def test_incomplete_matching_stopped_evidence_still_blocks_release(store):
    token = admit(store).decision.reservation
    current = snapshot(store, evidence(token), complete=False)
    row, = store.reconcile_jobs(current).rows
    assert row.status == "matched_stopped" and not row.release_review_available
    with pytest.raises(ValueError, match="matched-stopped"):
        preview(store, token, current)


@pytest.mark.parametrize("variant,expected", [
    ("other_token", "reservation_id_mismatch"),
    ("no_token", "reservation_id_mismatch"),
    ("role_swap", "demand_mismatch"),
    ("unknown_budget", "demand_mismatch"),
    ("wrong_owner", "conflicting_job_reference"),
])
def test_conflicts_retain_claim_even_when_job_reported_stopped(store, variant, expected):
    token = admit(store).decision.reservation
    job = evidence(token)
    if variant == "other_token":
        job = replace(job, reservation_id=str(uuid4()))
    elif variant == "no_token":
        job = replace(job, reservation_id=None)
    elif variant == "role_swap":
        job = replace(job, demand=demand(download=30, output=20))
        assert job.demand.totals == token.demand.totals
    elif variant == "unknown_budget":
        job = replace(job, demand=demand(download=None))
    else:
        job = replace(job, demand=demand("different"))
    current = snapshot(store, job)
    row = next(r for r in store.reconcile_jobs(current).rows if r.reservation == token)
    assert row.status == expected and not row.release_review_available
    with pytest.raises(ValueError, match="matched-stopped"):
        preview(store, token, current)
    assert store.outstanding == (token,)


def test_unreserved_jobs_and_missing_claims_are_visible(store):
    jobs = (JobEvidence(demand("pending"), None, "pending"),
            JobEvidence(demand("running"), None, "running"),
            JobEvidence(demand("missing"), str(uuid4()), "stopped"))
    report = store.reconcile_jobs(snapshot(store, *jobs))
    assert [(r.job_id, r.status) for r in report.rows] == [
        ("missing", "missing_reservation"), ("pending", "unreserved_job"),
        ("running", "unreserved_running")]
    assert all(not r.release_review_available for r in report.rows)
    assert not store.history() and not backups(store)


@pytest.mark.parametrize("variant", ["duplicate_job", "duplicate_claim", "mutable_jobs",
                                      "invalid_state", "invalid_id", "invalid_revision", "invalid_complete"])
def test_malformed_job_evidence_refused(store, variant):
    token = admit(store).decision.reservation
    job = evidence(token)
    with pytest.raises(ValueError):
        if variant == "duplicate_job":
            snapshot(store, job, replace(job, reservation_id=None))
        elif variant == "duplicate_claim":
            snapshot(store, job, replace(job, demand=demand("another")))
        elif variant == "mutable_jobs":
            replace(snapshot(store, job), jobs=[job])
        elif variant == "invalid_state":
            replace(job, writer_state="crashed")
        elif variant == "invalid_id":
            replace(job, reservation_id="not-a-uuid")
        elif variant == "invalid_revision":
            snapshot(store, job, revision=True)
        else:
            snapshot(store, job, complete=1)


@pytest.mark.parametrize("field,value", [("scope", "other"), ("store_id", str(uuid4()))],
                         ids=("wrong_scope", "wrong_store_id"))
def test_exact_store_and_scope_binding(store, field, value):
    token = admit(store).decision.reservation
    current = replace(snapshot(store, evidence(token)), **{field: value})
    with pytest.raises(ValueError, match="store and scope"):
        store.reconcile_jobs(current)
    with pytest.raises(ValueError, match="store and scope"):
        preview(store, token, current)


def test_explicit_release_after_reopen_preserves_audit_backup_and_other_claim(store):
    token = admit(store).decision.reservation
    other = admit(store, demand("two", download=5, output=0, scratch=0)).decision.reservation
    with closing(reopen(store)) as opened:
        current = snapshot(opened, evidence(token), evidence(other, "running"))
        plan = preview(opened, token, current)
        for options in ({"confirmed": True}, {"writes_stopped": True},
                        {"confirmed": True, "writes_stopped": 1}):
            with pytest.raises(PermissionError):
                opened.confirm_reconciled_release(plan, current_snapshot=current, **options)
        with pytest.raises(ValueError, match="current issued"):
            confirm(opened, replace(plan), current)
        with pytest.raises(ValueError, match="current issued"):
            opened.confirm_release(plan, writes_stopped=True, confirmed=True)
        result = confirm(opened, plan, replace(current))
        assert result.saved.reservation == token and result.saved.action == "release"
        assert result.saved.reason == "Job reconciliation (snapshot revision 7, reported stopped): Fixture worker joined"
        assert opened.outstanding == (other,)
        with closing(sqlite3.connect(result.backup_path.as_uri() + "?mode=ro", uri=True)) as db:
            assert db.execute("SELECT COUNT(*) FROM reservation_history").fetchone() == (2,)
        with pytest.raises(ValueError, match="current issued"):
            confirm(opened, plan, current)
    with closing(reopen(store)) as reopened:
        assert reopened.outstanding == (other,) and len(reopened.history()) == 3
        assert reopened.reconcile_jobs(current).rows[0].status == "missing_reservation"


@pytest.mark.parametrize("change", ["revision", "state", "incomplete", "scope", "absent"])
def test_changed_job_snapshot_refuses_confirmation_without_write(store, change):
    token = admit(store).decision.reservation
    current = snapshot(store, evidence(token))
    plan = preview(store, token, current)
    changes = {"revision": replace(current, revision=8),
               "state": snapshot(store, evidence(token, "running")),
               "incomplete": replace(current, complete=False),
               "scope": replace(current, scope="other"), "absent": snapshot(store)}
    before, saved = store.store.path.read_bytes(), backups(store)
    with pytest.raises(ValueError, match="Job snapshot changed"):
        confirm(store, plan, changes[change])
    with pytest.raises(ValueError, match="current issued"):
        confirm(store, plan, current)
    assert store.store.path.read_bytes() == before and backups(store) == saved
    assert store.outstanding == (token,)


def test_competing_handle_history_change_refuses_release(store):
    token = admit(store).decision.reservation
    current = snapshot(store, evidence(token))
    plan = preview(store, token, current)
    with closing(reopen(store)) as other:
        admit(other, demand("two", download=5, output=0, scratch=0))
    before, saved = store.store.path.read_bytes(), backups(store)
    with pytest.raises(ValueError, match="history changed"):
        confirm(store, plan, current)
    assert store.store.path.read_bytes() == before and backups(store) == saved


@pytest.mark.parametrize("stage", ["backup", "post_insert"])
def test_reconciled_release_rollback_retains_claim(store, monkeypatch, stage):
    token = admit(store).decision.reservation
    current = snapshot(store, evidence(token))
    plan = preview(store, token, current)
    original_read = store._read
    if stage == "backup":
        def fail(*args):
            raise RuntimeError("injected failure")
        monkeypatch.setattr(store, "_backup", fail)
    else:
        def fail(db):
            result = original_read(db)
            if len(result) == 2:
                raise RuntimeError("injected failure")
            return result
        monkeypatch.setattr(store, "_read", fail)
    with pytest.raises(RuntimeError, match="injected failure"):
        confirm(store, plan, current)
    assert store.outstanding == (token,) and len(store.history()) == 1
