"""Durable job lifecycle tests; synthetic jobs, capacity and fixture databases only."""
from contextlib import closing
from dataclasses import replace
import json
import sqlite3
from uuid import uuid4

import pytest

from game_archive_manager.library.persistent_job_journal import PersistentJobJournal
from game_archive_manager.library.persistent_storage_reservations import PersistentStorageReservations
from test_persistent_storage_reservations import store, admit, release, reopen
from test_storage_reservation import demand


@pytest.fixture
def journal(store):
    service = PersistentJobJournal.create(store, development_mode=True)
    yield service
    service.close()


def queue(journal, request=None, kind="download"):
    return journal.confirm(journal.preview_queue(
        request or demand(), kind, reason="Fixture job queued"), confirmed=True)


def transition(journal, action, job="one", **kwargs):
    return journal.confirm(journal.preview_transition(
        job, action, reason="Fixture " + action, **kwargs),
        confirmed=True, writes_stopped=action == "stop")


def bind(journal, store, request=None):
    token = admit(store, request).decision.reservation
    transition(journal, "bind", job=token.demand.job_id, reservation_id=token.reservation_id)
    return token


def backup_paths(journal):
    return tuple(journal.store.path.parent.glob("pre_job.*.sqlite3"))


def test_full_lifecycle_reopens_and_preserves_both_histories(journal, store):
    before = store.store.path.read_bytes()
    result = queue(journal)
    assert result.saved.revision == 1 and result.saved.record.state == "queued"
    assert result.backup_path.is_file()
    with closing(sqlite3.connect(result.backup_path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT COUNT(*) FROM job_history").fetchone() == (0,)
    assert store.store.path.read_bytes() == before
    token = bind(journal, store)
    started = transition(journal, "start").saved.record
    assert started.state == "started" and started.reservation_id == token.reservation_id
    assert str(started.attempt_id)
    journal.close()
    with closing(reopen(store)) as ledger, closing(PersistentJobJournal.open(
            journal.store, ledger, development_mode=True)) as opened:
        assert opened.jobs == (started,)
        snap = opened.snapshot()
        assert snap.revision == 3 and snap.complete is False
        assert snap.jobs[0].writer_state == "unknown"
        row, = ledger.reconcile_jobs(snap).rows
        assert row.status == "matched_unknown" and not row.release_review_available
        stopped = transition(opened, "stop", outcome="completed").saved.record
        assert stopped.attempt_id == started.attempt_id and stopped.state == "stopped"
        assert ledger.outstanding == (token,)
        assert opened.snapshot().jobs[0].writer_state == "unknown"
        with pytest.raises(ValueError, match="matched-stopped"):
            ledger.preview_reconciled_release(opened.snapshot(), token.reservation_id, reason="Not live evidence")
        with pytest.raises(ValueError, match="recorded reservation release"):
            transition(opened, "ack_release")
        release(ledger, token)
        finished = transition(opened, "ack_release").saved.record
        assert finished.state == "finished" and finished.release_revision == 2
        assert finished.reservation_id == token.reservation_id and finished.outcome == "completed"
        assert opened.snapshot().jobs[0].reservation_id is None
        assert [e.action for e in opened.history()] == ["queue", "bind", "start", "stop", "ack_release"]
        assert [e.action for e in ledger.history()] == ["admit", "release"]
        assert not ledger.outstanding
        with pytest.raises(ValueError, match="Invalid job lifecycle"):
            transition(opened, "retry")


@pytest.mark.parametrize("outcome", ["failed", "interrupted"])
def test_retry_retains_job_id_but_uses_fresh_claim_and_attempt(journal, store, outcome):
    request = demand()
    queue(journal, request, "extract")
    first = bind(journal, store, request)
    attempt = transition(journal, "start").saved.record.attempt_id
    transition(journal, "stop", outcome=outcome)
    with pytest.raises(ValueError, match="Invalid job lifecycle"):
        transition(journal, "retry")
    release(store, first)
    transition(journal, "ack_release")
    reset = transition(journal, "retry").saved.record
    assert reset.demand == request and reset.kind == "extract" and reset.state == "queued"
    assert reset.reservation_id is None and reset.attempt_id is None and reset.outcome is None
    second = bind(journal, store, request)
    again = transition(journal, "start").saved.record
    assert second.reservation_id != first.reservation_id and again.attempt_id != attempt
    assert journal.history()[2].record.attempt_id == attempt
    assert journal.history()[4].record.release_revision == 2


def test_cancel_queued_and_cancel_reserved_without_start(journal, store):
    queue(journal, demand("queued"))
    cancelled = transition(journal, "cancel_queued", job="queued").saved.record
    assert cancelled.state == "cancelled" and cancelled.outcome == "cancelled"
    with pytest.raises(ValueError, match="Invalid job lifecycle"):
        transition(journal, "retry", job="queued")
    queue(journal)
    token = bind(journal, store)
    with pytest.raises(ValueError, match="Invalid job lifecycle"):
        transition(journal, "stop", outcome="completed")
    stopped = transition(journal, "stop", outcome="cancelled").saved.record
    assert stopped.attempt_id is None and store.outstanding == (token,)
    release(store, token)
    transition(journal, "ack_release")
    with pytest.raises(ValueError, match="Invalid job lifecycle"):
        transition(journal, "retry")


def test_read_only_preview_and_confirmation_gates(journal, store):
    before = journal.store.path.read_bytes()
    plan = journal.preview_queue(demand(), "download", reason="Fixture queue")
    assert journal.store.path.read_bytes() == before and not backup_paths(journal)
    with pytest.raises(PermissionError):
        journal.confirm(plan, confirmed=1)
    with pytest.raises(ValueError, match="current issued"):
        journal.confirm(replace(plan), confirmed=True)
    assert not journal.history()
    journal.confirm(plan, confirmed=True)
    bind(journal, store)
    transition(journal, "start")
    plan = journal.preview_transition("one", "stop", outcome="failed", reason="Fixture stop")
    for attestation in (False, 1):
        with pytest.raises(PermissionError, match="stopped-write"):
            journal.confirm(plan, confirmed=True, writes_stopped=attestation)
    assert journal.jobs[0].state == "started" and store.outstanding
    journal.confirm(plan, confirmed=True, writes_stopped=True)
    assert journal.jobs[0].state == "stopped" and store.outstanding


@pytest.mark.parametrize("variant", ["different_job", "different_budgets", "unknown_id", "released"])
def test_bind_requires_exact_outstanding_claim(journal, store, variant):
    queue(journal)
    if variant == "different_job":
        token = admit(store, demand("other")).decision.reservation
    elif variant == "different_budgets":
        token = admit(store, demand(download=30, output=20)).decision.reservation
    else:
        token = admit(store).decision.reservation
    rid = str(uuid4()) if variant == "unknown_id" else token.reservation_id
    if variant == "released":
        release(store, token)
    with pytest.raises(ValueError):
        transition(journal, "bind", reservation_id=rid)
    assert journal.jobs[0].state == "queued" and len(journal.history()) == 1


def test_start_refuses_released_claim_and_reports_mismatch(journal, store):
    queue(journal)
    token = bind(journal, store)
    release(store, token)
    with pytest.raises(ValueError, match="outstanding reservation"):
        transition(journal, "start")
    row, = store.reconcile_jobs(journal.snapshot()).rows
    assert row.status == "missing_reservation" and not row.release_review_available
    assert journal.jobs[0].state == "reserved"


@pytest.mark.parametrize("action", ["start", "retry", "ack_release", "stop"])
def test_invalid_transition_from_queued_refused(journal, action):
    queue(journal)
    with pytest.raises(ValueError):
        transition(journal, action, **({"outcome": "failed"} if action == "stop" else {}))
    assert len(journal.history()) == 1


def test_duplicate_job_and_inapplicable_parameters_refused(journal):
    queue(journal)
    with pytest.raises(ValueError, match="already exists"):
        queue(journal)
    with pytest.raises(ValueError, match="applicable"):
        transition(journal, "start", reservation_id=str(uuid4()))
    with pytest.raises(ValueError, match="supported kind"):
        queue(journal, demand("other"), "unknown")


def test_competing_journal_handles_stale_preview_is_revoked(journal, store):
    plan = journal.preview_queue(demand(), "download", reason="Fixture first")
    with closing(PersistentJobJournal.open(journal.store, store, development_mode=True)) as other:
        queue(other, demand("two"))
    before, paths = journal.store.path.read_bytes(), backup_paths(journal)
    with pytest.raises(ValueError, match="history changed"):
        journal.confirm(plan, confirmed=True)
    with pytest.raises(ValueError, match="current issued"):
        journal.confirm(plan, confirmed=True)
    assert journal.store.path.read_bytes() == before and backup_paths(journal) == paths
    assert [j.demand.job_id for j in journal.jobs] == ["two"]


def test_competing_reservation_change_invalidates_start_preview(journal, store):
    queue(journal)
    token = bind(journal, store)
    plan = journal.preview_transition("one", "start", reason="Fixture start")
    with closing(reopen(store)) as other:
        release(other, token)
    before, paths = journal.store.path.read_bytes(), backup_paths(journal)
    with pytest.raises(ValueError, match="history changed"):
        journal.confirm(plan, confirmed=True)
    assert journal.store.path.read_bytes() == before and backup_paths(journal) == paths
    assert journal.jobs[0].state == "reserved"


@pytest.mark.parametrize("stage", ["backup", "post_insert", "ledger_changed"])
def test_failed_commit_retains_history(journal, store, monkeypatch, stage):
    plan = journal.preview_queue(demand(), "download", reason="Fixture queue")
    original = journal._read
    if stage == "backup":
        def fail(*args):
            raise RuntimeError("injected backup failure")
        monkeypatch.setattr(journal, "_backup", fail)
    elif stage == "post_insert":
        def fail(db):
            events = original(db)
            if events:
                raise RuntimeError("injected insert failure")
            return events
        monkeypatch.setattr(journal, "_read", fail)
    else:
        real_backup = journal._backup
        def fail(history):
            backup = real_backup(history)
            admit(store, demand("other"))
            return backup
        monkeypatch.setattr(journal, "_backup", fail)
    with pytest.raises((RuntimeError, ValueError), match="injected|changed before commit"):
        journal.confirm(plan, confirmed=True)
    assert not journal.history()


@pytest.mark.parametrize("tamper", ["schema", "noncanonical", "wrong_state", "changed_demand",
                                    "wrong_claim_revision", "wrong_ledger_revision", "missing_row"])
def test_reopen_refuses_corrupt_or_inconsistent_history(journal, store, tamper):
    queue(journal)
    bind(journal, store)
    transition(journal, "start")
    with closing(sqlite3.connect(journal.store.path)) as db, db:
        if tamper == "schema":
            db.execute("CREATE TABLE unexpected(x)")
        elif tamper == "missing_row":
            db.execute("DELETE FROM job_history WHERE revision=2")
        else:
            raw, = db.execute("SELECT payload_json FROM job_history WHERE revision=3").fetchone()
            item = json.loads(raw)
            if tamper == "noncanonical":
                raw += " "
            else:
                if tamper == "wrong_state":
                    item["record"]["state"] = "finished"
                elif tamper == "changed_demand":
                    item["record"]["demand"]["download"]["bytes_required"] = 42
                elif tamper == "wrong_claim_revision":
                    item["record"]["admission_revision"] = 9
                else:
                    item["ledger_revision"] = 99
                raw = json.dumps(item, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
            db.execute("UPDATE job_history SET payload_json=? WHERE revision=3", (raw,))
    with pytest.raises(ValueError):
        PersistentJobJournal.open(journal.store, store, development_mode=True)


def test_exact_bound_store_and_explicit_development_required(journal, store):
    with pytest.raises(PermissionError):
        PersistentJobJournal.create(store)
    with pytest.raises(PermissionError):
        PersistentJobJournal.open(journal.store, store)
    with closing(PersistentStorageReservations.create(store.store.fixture_root, store.store.scope,
            safety_floor_bytes=10, development_mode=True)) as other:
        with pytest.raises(ValueError, match="bound reservation"):
            PersistentJobJournal.open(journal.store, other, development_mode=True)
    with pytest.raises(ValueError, match="identity"):
        PersistentJobJournal.open(replace(journal.store, journal_id=str(uuid4())), store,
                                  development_mode=True)


def test_journal_reports_multiple_jobs_without_release_authority(journal, store):
    queue(journal, demand("two", download=1, output=0, scratch=0))
    queue(journal)
    token = bind(journal, store)
    transition(journal, "start")
    transition(journal, "stop", outcome="interrupted")
    orphan = admit(store, demand("orphan", download=1, output=0, scratch=0)).decision.reservation
    snap = journal.snapshot()
    report = store.reconcile_jobs(snap)
    assert [(row.job_id, row.status) for row in report.rows] == [
        ("one", "matched_unknown"), ("orphan", "job_evidence_unavailable"), ("two", "unreserved_job")]
    assert not any(row.release_review_available for row in report.rows)
    assert store.outstanding == (token, orphan)
