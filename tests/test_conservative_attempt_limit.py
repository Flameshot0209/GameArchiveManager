"""A durable opt-in one-attempt constraint on the real synthetic engine gate."""
from contextlib import closing
from dataclasses import replace
import json
import sqlite3

import pytest

from game_archive_manager.library.dual_engine_lifetime_gate import DualEngineLifetimeGate
from game_archive_manager.library.dual_engine_planner import plan_dual_engine
from game_archive_manager.library.dual_engine_batch import run_reviewed_batch
from test_dual_engine_attempt_lifecycle import finish
from test_dual_engine_queue_session import session, settle
from test_dual_engine_synthetic_extraction import prepare, DOWNLOAD_BYTES
from test_dual_linked_queue_session import catalog, session as linked_session, dispatch, settle as linked_settle
from test_persistent_job_journal import journal
from test_persistent_storage_reservations import store


@pytest.fixture
def conservative(journal, store):
    return DualEngineLifetimeGate.create(journal, store, development_mode=True, max_live_attempts=1)


def plan(journal, limit=1):
    return plan_dual_engine(journal, development_mode=True, max_live_attempts=limit)


def start(gate, lease, reviewed, job_id):
    with gate.admission(lease) as admission:
        return admission.start_reviewed(reviewed, job_id, reason="Explicit conservative test",
                                        confirmed=True)


def test_limit_persisted_in_every_lock_and_cannot_be_elevated(conservative, journal, store):
    assert conservative.store.max_live_attempts == 1
    for lock in conservative.store.locks:
        with closing(sqlite3.connect(lock.path.as_uri()+"?mode=ro", uri=True)) as db:
            raw = db.execute("SELECT identity_json FROM gate_identity").fetchone()[0]
            assert json.loads(raw)[-1] == {"max_live_attempts": 1}
    before = journal.history(), store.history()
    other = DualEngineLifetimeGate.open(conservative.store, journal, store, development_mode=True)
    assert other.store.max_live_attempts == 1
    with pytest.raises(ValueError, match="identity"):
        DualEngineLifetimeGate.open(replace(conservative.store, max_live_attempts=2),
                                    journal, store, development_mode=True)
    assert (journal.history(), store.history()) == before


def test_default_retains_original_identity_shape(journal, store):
    gate = DualEngineLifetimeGate.create(journal, store, development_mode=True)
    assert gate.store.max_live_attempts == 2
    for lock in gate.store.locks:
        with closing(sqlite3.connect(lock.path.as_uri()+"?mode=ro", uri=True)) as db:
            data = json.loads(db.execute("SELECT identity_json FROM gate_identity").fetchone()[0])
            assert len(data) == 5 and data[-1] == lock.role
    with pytest.raises(ValueError, match="identity"):
        DualEngineLifetimeGate.open(replace(gate.store, max_live_attempts=1),
                                    journal, store, development_mode=True)


@pytest.mark.parametrize("limit", [True, 0, -1, 3, None, "1"])
def test_invalid_limit_refused_before_gate_creation(journal, store, limit):
    before = journal.history(), store.history()
    with pytest.raises(ValueError):
        DualEngineLifetimeGate.create(journal, store, development_mode=True, max_live_attempts=limit)
    with pytest.raises(ValueError):
        plan(journal, limit)
    assert not tuple(store.store.path.parent.glob("worker_gate*"))
    assert (journal.history(), store.history()) == before


@pytest.mark.parametrize("first", ["download", "extract"])
def test_conservative_plan_distinguishes_profile_wait_from_shared_volume(conservative, journal, store, first):
    prepare(conservative, journal, store, first=first)
    before = journal.history(), store.history()
    one, two = plan(journal), plan(journal, 2)
    assert one.max_live_attempts == 1 and two.max_live_attempts == 2
    assert [r.job.kind for r in one.proposed] == [first]
    assert [r.status for r in one.rows] == ["proposed", "waiting_profile_capacity"]
    assert len(two.proposed) == 2
    assert (journal.history(), store.history()) == before
    with conservative.hold_engine(first) as lease:
        with pytest.raises(ValueError, match="Scheduling evidence changed"):
            start(conservative, lease, two, first)
    assert (journal.history(), store.history()) == before


@pytest.mark.parametrize("opposite_handle", ["same", "reopened"])
def test_second_attempt_refused_under_admission_then_allowed_after_settlement(conservative, journal, store, opposite_handle):
    prepare(conservative, journal, store)
    other = conservative if opposite_handle == "same" else DualEngineLifetimeGate.open(
        conservative.store, journal, store, development_mode=True)
    with conservative.hold_engine("download") as dl, other.hold_engine("extract") as ex:
        token = start(conservative, dl, plan(journal), "download")
        before = journal.history(), store.history()
        with pytest.raises(ValueError, match="Conservative attempt limit"):
            start(other, ex, plan(journal), "extract")
        assert (journal.history(), store.history()) == before
        assert [j.state for j in journal.jobs] == ["started", "reserved"]
        finish(conservative, dl, token)
        token = start(other, ex, plan(journal), "extract")
        finish(other, ex, token)
    assert not store.outstanding
    assert [e.action for e in journal.history() if e.action in ("start","stop")] == [
        "start","stop","start","stop"]


@pytest.mark.parametrize("first", ["download", "extract"])
def test_actual_fixture_workers_complete_sequentially_with_same_outputs(conservative, journal, store, first):
    dl, ex, dc, xc = prepare(conservative, journal, store, first=first)
    workers = (dl, ex) if first == "download" else (ex, dl)
    before = journal.history(), store.history()
    with pytest.raises(ValueError, match="Scheduling evidence changed"):
        run_reviewed_batch(conservative, plan(journal, 2), workers, development_mode=True,
                           confirmed=True)
    assert (journal.history(), store.history()) == before
    q = session(conservative, workers)
    outputs = {}
    for kind in (first, "extract" if first == "download" else "download"):
        review = q.review_next()
        assert review.job_ids == (kind,) and review.plan.max_live_attempts == 1
        batch = q.run_next(review, confirmed=True)
        assert len(batch.attempts) == 1
        result = batch.attempts[0].result
        assert result.outcome == "completed", batch
        outputs[kind] = result
        settle(q)
    assert q.review_next().status == "complete" and not store.outstanding
    assert dl.partial_path.read_bytes() == DOWNLOAD_BYTES
    assert (outputs["extract"].folder / "first.bin").read_bytes() == b"abc"
    assert [e.action for e in journal.history() if e.action in ("start","stop")] == [
        "start","stop","start","stop"]


def test_linked_publication_and_extraction_still_work(conservative, journal, store):
    pairs = catalog(conservative, journal, store, 1)
    s = linked_session(conservative, pairs)
    assert dispatch(s, "download_ready").stage == "publication_required"
    assert dispatch(s, "publication_required").status == "validated_final"
    linked_settle(s, "download_settlement_required")
    result = dispatch(s, "extraction_ready")
    assert result.outcome == "completed" and (result.folder / "first.bin").read_bytes() == b"abc"
    linked_settle(s, "extraction_settlement_required")
    assert s.review_next().stage == "complete" and not store.outstanding
