"""Cooperative worker ownership on isolated synthetic SQLite fixtures."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import sqlite3
import subprocess
import sys
from uuid import uuid4

import pytest

from game_archive_manager.library.cooperative_worker_gate import (
    CooperativeWorkerGate, WorkerBusyError,
)
from game_archive_manager.library.persistent_job_journal import PersistentJobJournal
from test_persistent_job_journal import journal, queue, bind, transition
from test_persistent_storage_reservations import store, reopen, release
from test_storage_reservation import demand


@pytest.fixture
def gate(journal, store):
    return CooperativeWorkerGate.create(journal, store, development_mode=True)


def open_gate(gate, journal, store):
    return CooperativeWorkerGate.open(gate.store, journal, store, development_mode=True)


def ready(journal, store, request=None):
    queue(journal, request)
    return bind(journal, store, request)


def start(session, job="one"):
    return session.start(job, reason="Fixture start", confirmed=True)


def stop(session, owner, outcome="completed"):
    return session.stop(owner, outcome=outcome, reason="Fixture stopped",
                        writes_stopped=True, confirmed=True)


def reclaim(session, owner):
    return session.release_stopped(owner.job_id, owner.attempt_id, reason="Fixture joined",
                                   writes_stopped=True, confirmed=True)


def ack(session, owner):
    return session.acknowledge_release(owner.job_id, owner.attempt_id,
                                       reason="Fixture release acknowledged", confirmed=True)


def test_full_owned_attempt_retains_claim_until_explicit_release(gate, journal, store):
    token = ready(journal, store)
    with gate.hold() as session:
        owner = start(session)
        assert journal.jobs[0].attempt_id == owner.attempt_id
        assert journal.jobs[0].state == "started" and owner.reservation_id == token.reservation_id
        assert store.outstanding == (token,)
        assert not journal.snapshot().complete
        stop(session, owner)
        assert journal.jobs[0].state == "stopped" and store.outstanding == (token,)
        result = reclaim(session, owner)
        assert result.saved.action == "release" and not store.outstanding
        assert owner.attempt_id in result.saved.reason
        assert journal.jobs[0].state == "stopped"
        assert ack(session, owner).saved.record.state == "finished"
    assert [e.action for e in journal.history()] == ["queue", "bind", "start", "stop", "ack_release"]


def test_two_handles_and_nested_session_are_excluded(gate, journal, store):
    other = open_gate(gate, journal, store)
    ready(journal, store)
    before = journal.history(), store.history()
    with gate.hold():
        for target in (gate, other):
            with pytest.raises(WorkerBusyError):
                with target.hold():
                    pytest.fail("Second worker entered")
        assert (journal.history(), store.history()) == before
    with other.hold() as session:
        assert start(session).job_id == "one"


def test_live_gate_excludes_across_threads(gate, journal, store):
    other = open_gate(gate, journal, store)
    def competing():
        with other.hold():
            return "entered"
    with gate.hold() as session, ThreadPoolExecutor(max_workers=1) as pool:
        with pytest.raises(WorkerBusyError):
            pool.submit(competing).result(timeout=5)
        with pytest.raises(RuntimeError, match="owning thread"):
            pool.submit(start, session).result(timeout=5)


def test_native_process_lock_and_exit_retains_durable_attempt(gate, journal, store):
    token = ready(journal, store)
    with gate.hold() as session:
        owner = start(session)
    # Real independent Python process holds a transaction in the same gate.
    # No actual worker or file transfer is launched.
    script = ("import sqlite3,sys; "
              "db=sqlite3.connect(sys.argv[1],timeout=0); "
              "db.execute('BEGIN IMMEDIATE'); print('LOCKED',flush=True); "
              "sys.stdin.readline()")
    with subprocess.Popen([sys.executable, "-B", "-c", script, str(gate.store.path)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as process:
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                marker = pool.submit(process.stdout.readline).result(timeout=10)
                assert marker.strip() == "LOCKED"
                with pytest.raises(WorkerBusyError):
                    with gate.hold():
                        pytest.fail("Cross-process gate entered")
            except BaseException:
                process.kill()
                process.wait(timeout=10)
                raise
        try:
            process.communicate(input="exit\n", timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate(timeout=10)
            raise
        assert process.returncode == 0
    with gate.hold() as session:
        assert journal.jobs[0].attempt_id == owner.attempt_id
        assert store.outstanding == (token,)
        with pytest.raises(ValueError, match="current job state"):
            start(session)
        with pytest.raises(PermissionError, match="attestation"):
            session.recover_interrupted("one", owner.attempt_id, reason="No live evidence", confirmed=True)
        assert journal.jobs[0].state == "started"
        session.recover_interrupted("one", owner.attempt_id, reason="Fixture independently stopped",
                                    writes_stopped=True, confirmed=True)
        assert journal.jobs[0].outcome == "interrupted" and store.outstanding == (token,)


def test_exception_exit_does_not_stop_release_or_retry(gate, journal, store):
    token = ready(journal, store)
    with pytest.raises(RuntimeError, match="fixture failure"):
        with gate.hold() as session:
            owner = start(session)
            raise RuntimeError("fixture failure")
    assert journal.jobs[0].state == "started" and store.outstanding == (token,)
    with pytest.raises(RuntimeError, match="live worker session"):
        stop(session, owner)
    with gate.hold() as fresh:
        with pytest.raises(ValueError, match="ownership"):
            stop(fresh, owner)
        fresh.recover_interrupted(owner.job_id, owner.attempt_id, reason="Fixture verified stopped",
                                  writes_stopped=True, confirmed=True)
        reclaim(fresh, owner)
        ack(fresh, owner)
    transition(journal, "retry")
    second = bind(journal, store)
    with gate.hold() as fresh:
        next_owner = start(fresh)
        assert next_owner.attempt_id != owner.attempt_id
        assert next_owner.reservation_id == second.reservation_id != token.reservation_id
        with pytest.raises(ValueError, match="ownership"):
            stop(fresh, owner)
        stop(fresh, next_owner)


def test_reopen_exact_journal_and_ledger_recovers_only_with_attestation(gate, journal, store):
    token = ready(journal, store)
    with gate.hold() as session:
        owner = start(session)
    with closing(reopen(store)) as ledger, closing(PersistentJobJournal.open(
            journal.store, ledger, development_mode=True)) as opened:
        reopened = open_gate(gate, opened, ledger)
        with reopened.hold() as session:
            for attempt in (str(uuid4()), None):
                with pytest.raises(ValueError):
                    session.recover_interrupted("one", attempt, reason="Wrong attempt",
                                                writes_stopped=True, confirmed=True)
            session.recover_interrupted("one", owner.attempt_id, reason="Fixture stopped",
                                        writes_stopped=True, confirmed=True)
            assert opened.jobs[0].outcome == "interrupted" and ledger.outstanding == (token,)


@pytest.mark.parametrize("confirmed,writes_stopped", [(False, True), (True, False), (True, 1), (1, True)])
def test_stop_and_release_require_exact_boolean_confirmation(gate, journal, store, confirmed, writes_stopped):
    token = ready(journal, store)
    with gate.hold() as session:
        with pytest.raises(PermissionError):
            session.start("one", reason="Fixture", confirmed=1)
        owner = start(session)
        with pytest.raises(PermissionError):
            session.stop(owner, outcome="completed", reason="Fixture", confirmed=confirmed,
                         writes_stopped=writes_stopped)
        assert journal.jobs[0].state == "started"
        stop(session, owner)
        with pytest.raises(PermissionError):
            session.release_stopped("one", owner.attempt_id, reason="Fixture", confirmed=confirmed,
                                    writes_stopped=writes_stopped)
        assert store.outstanding == (token,)


def test_exact_session_ownership_and_one_attempt_at_a_time(gate, journal, store):
    ready(journal, store)
    ready(journal, store, demand("two", download=1, output=0, scratch=0))
    with gate.hold() as session:
        owner = start(session)
        with pytest.raises(ValueError, match="ownership"):
            stop(session, replace(owner))
        with pytest.raises(RuntimeError, match="Current attempt"):
            start(session, "two")
        with pytest.raises(RuntimeError, match="Current attempt"):
            reclaim(session, owner)
        stop(session, owner)
        second = start(session, "two")
        assert second.job_id == "two"
        stop(session, second)


def test_release_before_stop_refused_even_after_session_exit(gate, journal, store):
    token = ready(journal, store)
    with gate.hold() as session:
        owner = start(session)
    with gate.hold() as fresh:
        with pytest.raises(ValueError, match="current job state"):
            reclaim(fresh, owner)
        assert store.outstanding == (token,)


def test_release_ack_gap_can_be_recovered_without_repeating_release(gate, journal, store):
    ready(journal, store)
    with gate.hold() as session:
        owner = start(session)
        stop(session, owner)
        reclaim(session, owner)
    before = store.history()
    with gate.hold() as fresh:
        with pytest.raises(ValueError, match="outstanding reservation"):
            reclaim(fresh, owner)
        ack(fresh, owner)
    assert store.history() == before and journal.jobs[0].state == "finished"


def test_ack_requires_real_release_and_preserves_claim(gate, journal, store):
    token = ready(journal, store)
    with gate.hold() as session:
        owner = start(session)
        stop(session, owner)
        with pytest.raises(ValueError, match="recorded reservation release"):
            ack(session, owner)
    assert store.outstanding == (token,) and journal.jobs[0].state == "stopped"


def test_failed_start_or_stop_does_not_grant_or_revoke_ownership(gate, journal, store, monkeypatch):
    token = ready(journal, store)
    original = journal._backup
    def fail(*args):
        raise RuntimeError("fixture backup failure")
    with gate.hold() as session:
        monkeypatch.setattr(journal, "_backup", fail)
        with pytest.raises(RuntimeError, match="backup failure"):
            start(session)
        assert journal.jobs[0].state == "reserved"
        monkeypatch.setattr(journal, "_backup", original)
        owner = start(session)
        monkeypatch.setattr(journal, "_backup", fail)
        with pytest.raises(RuntimeError, match="backup failure"):
            stop(session, owner)
        assert journal.jobs[0].state == "started" and store.outstanding == (token,)
        with pytest.raises(RuntimeError, match="Current attempt"):
            reclaim(session, owner)
        monkeypatch.setattr(journal, "_backup", original)
        stop(session, owner)


def test_gate_unique_per_reservation_store_and_bound_to_one_journal(gate, journal, store):
    with pytest.raises(FileExistsError):
        CooperativeWorkerGate.create(journal, store, development_mode=True)
    with closing(PersistentJobJournal.create(store, development_mode=True)) as other:
        with pytest.raises(FileExistsError):
            CooperativeWorkerGate.create(other, store, development_mode=True)
        with pytest.raises(ValueError, match="bound journal"):
            open_gate(gate, other, store)
    with pytest.raises(PermissionError):
        CooperativeWorkerGate.open(gate.store, journal, store)
    with pytest.raises(ValueError, match="identity"):
        CooperativeWorkerGate.open(replace(gate.store, gate_id=str(uuid4())), journal, store,
                                   development_mode=True)


@pytest.mark.parametrize("tamper", ["schema", "identity", "format"])
def test_invalid_gate_refused_before_any_lifecycle_change(gate, journal, store, tamper):
    ready(journal, store)
    before = journal.history(), store.history()
    with closing(sqlite3.connect(gate.store.path)) as db, db:
        if tamper == "schema":
            db.execute("CREATE TABLE unexpected(x)")
        elif tamper == "identity":
            db.execute("UPDATE gate_identity SET identity_json='invalid'")
        else:
            db.execute("PRAGMA user_version=2")
    with pytest.raises(ValueError, match="identity"):
        with gate.hold():
            pytest.fail("Invalid gate entered")
    assert (journal.history(), store.history()) == before


def test_replaced_gate_path_refused(gate, journal, store):
    path = gate.store.path
    path.rename(path.with_suffix(".old"))
    path.write_bytes(b"replacement")
    with pytest.raises(ValueError, match="identity"):
        with gate.hold():
            pytest.fail("Replacement gate entered")


def test_start_refuses_missing_reservation(gate, journal, store):
    token = ready(journal, store)
    release(store, token)
    with gate.hold() as session:
        with pytest.raises(ValueError, match="outstanding reservation"):
            start(session)
    assert journal.jobs[0].state == "reserved"


def test_unresolved_historical_attempt_blocks_other_jobs_until_reconciled(gate, journal, store):
    ready(journal, store)
    ready(journal, store, demand("two", download=1, output=0, scratch=0))
    with gate.hold() as session:
        owner = start(session)
    with gate.hold() as fresh:
        with pytest.raises(ValueError, match="Unresolved historical attempt"):
            start(fresh, "two")
        fresh.recover_interrupted("one", owner.attempt_id, reason="Fixture stopped",
                                  writes_stopped=True, confirmed=True)
        other = start(fresh, "two")
        stop(fresh, other)
    assert len(store.outstanding) == 2


def test_verify_ownership_is_read_only(gate, journal, store):
    ready(journal, store)
    with gate.hold() as session:
        owner = start(session)
        before = journal.history(), store.history()
        assert session.verify_ownership(owner) == journal.jobs[0]
        assert (journal.history(), store.history()) == before


def test_verify_ownership_rejects_equal_forgery(gate, journal, store):
    ready(journal, store)
    with gate.hold() as session:
        owner = start(session)
        with pytest.raises(ValueError, match="ownership"):
            session.verify_ownership(replace(owner))
        assert session.verify_ownership(owner) == journal.jobs[0]


def test_verify_ownership_rejects_stopped_attempt(gate, journal, store):
    ready(journal, store)
    with gate.hold() as session:
        owner = start(session)
        stop(session, owner)
        with pytest.raises(ValueError, match="ownership"):
            session.verify_ownership(owner)


def test_verify_ownership_rejects_expired_session(gate, journal, store):
    ready(journal, store)
    with gate.hold() as session:
        owner = start(session)
    with pytest.raises(RuntimeError, match="live worker session"):
        session.verify_ownership(owner)
    with gate.hold() as fresh:
        with pytest.raises(ValueError, match="ownership"):
            fresh.verify_ownership(owner)


def test_verify_ownership_rejects_other_thread(gate, journal, store):
    ready(journal, store)
    with gate.hold() as session, ThreadPoolExecutor(max_workers=1) as pool:
        owner = start(session)
        with pytest.raises(RuntimeError, match="owning thread"):
            pool.submit(session.verify_ownership, owner).result(timeout=5)


def test_verify_ownership_rejects_missing_claim(gate, journal, store):
    token = ready(journal, store)
    with gate.hold() as session:
        owner = start(session)
        # Deliberately simulate a noncooperating fixture ledger writer.
        release(store, token)
        before = journal.history(), store.history()
        with pytest.raises(ValueError):
            session.verify_ownership(owner)
        assert (journal.history(), store.history()) == before
