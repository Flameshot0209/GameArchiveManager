"""Durable manual decision flags on generated metadata and disposable databases."""
from dataclasses import replace
from pathlib import Path
from tempfile import mkdtemp
import json
import sqlite3
from contextlib import closing

import pytest

from game_archive_manager.library import decision_journal as module
from game_archive_manager.library.decision_journal import DecisionJournal
from game_archive_manager.library.digital import DigitalArchive
from test_archive_match_catalog import library
from test_source_adapter import setup, capture, catalog, review
from test_source_selection import candidate


@pytest.fixture
def journal(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "mkdtemp",
                        lambda *, prefix: mkdtemp(prefix=prefix, dir=tmp_path))
    return DecisionJournal.create(development_mode=True)


@pytest.fixture
def ambiguous(setup):
    path, _, vid, *_ = setup
    snapshot = capture(path)
    source = catalog(candidate("a", title="Game One"), candidate("b", title="Old Game"))
    reviewed = review(snapshot, vid, source)
    assert reviewed.selection.status == "ambiguous_best_rank"
    return path, snapshot, source, reviewed


def flag(journal, ambiguous, revision=0):
    _, snapshot, source, reviewed = ambiguous
    return journal.flag(reviewed, snapshot, source, expected_revision=revision,
                        development_mode=True)


def state(journal):
    return journal.snapshot(development_mode=True)


def opened(journal, f, revision=1):
    return journal.open_review(f.flag_id, expected_revision=revision,
                               confirmed=True, development_mode=True)


def test_saved_search_open_defer_and_restart(journal, ambiguous):
    path, snapshot, source, reviewed = ambiguous
    before = path.read_bytes()
    f = flag(journal, ambiguous)
    assert f.status == "needs_review"
    assert f.context.version_id == reviewed.selection.request.version_id
    assert f.context.source_revision == source.revision
    assert f.context.title_keys == reviewed.result.query.title_keys
    saved = json.loads(f.context.evidence_json)
    assert saved["query"]["request"]["version_id"] == f.context.version_id
    assert [d["candidate"]["candidate_id"] for d in saved["selection"]["decisions"]] == ["a", "b"]
    assert state(journal).excluded_version_ids == (f.context.version_id,)
    # Only flagged versions are excluded; unrelated pending game remains eligible.
    assert set(snapshot.pending_version_ids) - set(state(journal).excluded_version_ids)
    opened_flag = opened(journal, f)
    assert opened_flag.status == "review_open" and opened_flag.session_id
    reopened = DecisionJournal.reopen(journal.path, journal.store_id, development_mode=True)
    assert state(reopened).flags == (opened_flag,)
    deferred = reopened.close_review(f.flag_id, opened_flag.session_id,
                                     expected_revision=2, development_mode=True)
    assert deferred.status == "deferred" and deferred.session_id is None
    assert deferred.context == f.context
    assert flag(reopened, ambiguous, 3) == deferred
    assert state(reopened).revision == 3  # automatic reflag does not reopen
    again = opened(reopened, deferred, 3)
    assert again.session_id != opened_flag.session_id
    assert again.context == f.context
    assert path.read_bytes() == before


def test_stale_or_wrong_session_refused_without_writes(journal, ambiguous):
    f = flag(journal, ambiguous)
    active = opened(journal, f)
    before = journal.path.read_bytes()
    with pytest.raises(ValueError, match="history changed"):
        journal.close_review(f.flag_id, active.session_id, expected_revision=1,
                             development_mode=True)
    with pytest.raises(ValueError, match="session"):
        journal.close_review(f.flag_id, f.flag_id, expected_revision=2, development_mode=True)
    with pytest.raises(ValueError, match="available"):
        opened(journal, f, 2)
    assert journal.path.read_bytes() == before


def test_duplicate_flag_idempotent_but_changed_context_refused(journal, ambiguous):
    f = flag(journal, ambiguous)
    assert flag(journal, ambiguous, 1) == f
    path, snap, source, old = ambiguous
    altered = replace(source, revision=source.revision + 1)
    fresh = review(snap, f.context.version_id, altered)
    before = journal.path.read_bytes()
    with pytest.raises(ValueError, match="different search"):
        journal.flag(fresh, snap, altered, expected_revision=1, development_mode=True)
    assert journal.path.read_bytes() == before and state(journal).revision == 1


def test_nonambiguous_and_stale_search_refused(journal, ambiguous):
    path, snap, source, old = ambiguous
    vid = old.selection.request.version_id
    unique = catalog(candidate(title="Game One"))
    for alternate in (unique, catalog()):
        result = review(snap, vid, alternate)
        with pytest.raises(ValueError, match="ambiguous"):
            journal.flag(result, snap, alternate, expected_revision=0, development_mode=True)
    with pytest.raises(ValueError, match="changed"):
        journal.flag(old, snap, replace(source, revision=2),
                     expected_revision=0, development_mode=True)
    DigitalArchive(path).mark_imported_verified(vid)
    with pytest.raises(ValueError, match="pending"):
        journal.flag(old, capture(path), source, expected_revision=0, development_mode=True)
    assert state(journal).revision == 0


def test_two_flags_independent_sessions(journal, ambiguous, setup):
    _, snap, _, old = ambiguous
    f = flag(journal, ambiguous)
    second_id = setup[-1]
    source = catalog(candidate("x", title="Game Two"), candidate("y", title="Game Two"))
    second = review(snap, second_id, source)
    other = journal.flag(second, snap, source, expected_revision=1, development_mode=True)
    a = opened(journal, f, 2)
    b = opened(journal, other, 3)
    assert a.session_id != b.session_id
    with pytest.raises(ValueError, match="session"):
        journal.close_review(f.flag_id, b.session_id, expected_revision=4, development_mode=True)
    journal.close_review(f.flag_id, a.session_id, expected_revision=4, development_mode=True)
    assert {row.status for row in state(journal).flags} == {"deferred", "review_open"}


def test_opt_in_and_foreign_store_refused(journal, ambiguous, tmp_path):
    f = flag(journal, ambiguous)
    with pytest.raises(PermissionError):
        journal.open_review(f.flag_id, expected_revision=1, development_mode=True)
    with pytest.raises(PermissionError):
        journal.snapshot()
    with pytest.raises(ValueError, match="Foreign"):
        DecisionJournal.reopen(journal.path, f.flag_id, development_mode=True)
    missing = tmp_path / "missing.sqlite3"
    with pytest.raises(ValueError, match="sidecar"):
        DecisionJournal.reopen(missing, journal.store_id, development_mode=True)
    assert not missing.exists()


def test_append_only_history_refuses_update_and_delete(journal, ambiguous):
    flag(journal, ambiguous)
    for statement in ("UPDATE decision_events SET action='open'",
                      "DELETE FROM decision_events"):
        with closing(sqlite3.connect(journal.path)) as db:
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                db.execute(statement)
    assert state(journal).revision == 1


def test_malformed_persisted_history_rejected(journal, ambiguous):
    f = flag(journal, ambiguous)
    # Only mutate our disposable fixture via an invalid appended event.
    with closing(sqlite3.connect(journal.path)) as db, db:
        db.execute("INSERT INTO decision_events VALUES (2,?,?,?)",
                   (f.flag_id, "defer", json.dumps(f.flag_id)))
    with pytest.raises(ValueError, match="transition"):
        DecisionJournal.reopen(journal.path, journal.store_id, development_mode=True)


def test_forged_context_refused_before_append(journal, ambiguous):
    _, snapshot, source, reviewed = ambiguous
    forged = replace(reviewed, selection=replace(reviewed.selection, decisions=()))
    with pytest.raises(ValueError, match="changed"):
        journal.flag(forged, snapshot, source, expected_revision=0, development_mode=True)
    assert state(journal).revision == 0


def bind(journal, ambiguous, active, *, total=None, transfer_id=None, candidate_id="a", revision=2):
    from uuid import uuid4
    _, snap, source, reviewed = ambiguous
    return journal.bind_fixture_transfer(active.flag_id, active.session_id,
        transfer_id or str(uuid4()), candidate_id, reviewed, snap, source,
        total_bytes=total, expected_revision=revision, confirmed=True, development_mode=True)


def event(journal, active, action, revision, **counts):
    return journal.record_fixture_transfer(active.flag_id, active.session_id,
        active.transfer.transfer_id, action, expected_revision=revision,
        development_mode=True, **counts)


def test_transfer_survives_window_close_restart_and_completion(journal, ambiguous):
    active = bind(journal, ambiguous, opened(journal, flag(journal, ambiguous)))
    assert active.status == "transferring" and active.transfer.percent is None
    progress = event(journal, active, "progress", 3, received_bytes=20, total_bytes=None)
    assert progress.transfer.percent is None
    progress = event(journal, active, "progress", 4, received_bytes=40, total_bytes=100)
    assert progress.transfer.percent == 40
    closed = journal.close_review(active.flag_id, active.session_id,
                                  expected_revision=5, development_mode=True)
    assert closed.status == "transferring" and not closed.session_open
    assert closed.transfer == progress.transfer and closed.session_id == active.session_id
    restored = DecisionJournal.reopen(journal.path, journal.store_id, development_mode=True)
    assert state(restored).flags == (closed,)
    complete = event(restored, active, "complete", 6, received_bytes=100, total_bytes=100)
    assert complete.status == "verification_pending" and complete.needs_verification
    assert complete.transfer.percent == 100
    assert event(restored, active, "complete", 7, received_bytes=100, total_bytes=100) == complete
    assert state(restored).revision == 7


@pytest.mark.parametrize("action,counts", [
    ("progress", {"received_bytes": 19, "total_bytes": 100}),
    ("progress", {"received_bytes": 21, "total_bytes": 101}),
    ("progress", {"received_bytes": 21, "total_bytes": None}),
    ("progress", {"received_bytes": 101, "total_bytes": 100}),
    ("progress", {"received_bytes": True, "total_bytes": 100}),
    ("complete", {"received_bytes": 99, "total_bytes": 100}),
    ("cancel", {"received_bytes": 20}),
])
def test_invalid_transfer_events_leave_journal_unchanged(journal, ambiguous, action, counts):
    active = bind(journal, ambiguous, opened(journal, flag(journal, ambiguous)), total=100)
    event(journal, active, "progress", 3, received_bytes=20, total_bytes=100)
    before = journal.path.read_bytes()
    with pytest.raises(ValueError):
        event(journal, active, action, 4, **counts)
    assert journal.path.read_bytes() == before
    assert state(journal).revision == 4


@pytest.mark.parametrize("action,status", [("cancel", "cancelled"), ("fail", "failed")])
def test_cancel_or_fail_retains_flag_and_reopens_only_on_explicit_action(journal, ambiguous, action, status):
    active = bind(journal, ambiguous, opened(journal, flag(journal, ambiguous)), total=100)
    terminal = event(journal, active, action, 3)
    assert terminal.status == status and not terminal.needs_verification
    assert terminal.context == active.context and terminal.transfer == active.transfer
    closed = journal.close_review(active.flag_id, active.session_id,
                                  expected_revision=4, development_mode=True)
    assert closed.status == status and not closed.session_open
    reopened = opened(journal, closed, 5)
    assert reopened.transfer is None and reopened.session_id != active.session_id
    with pytest.raises(ValueError, match="binding"):
        bind(journal, ambiguous, reopened, transfer_id=active.transfer.transfer_id, revision=6)


def test_transfer_identity_and_candidate_bound_to_exact_session(journal, ambiguous, setup):
    from uuid import uuid4
    f = flag(journal, ambiguous)
    active = opened(journal, f)
    with pytest.raises(ValueError, match="candidate"):
        bind(journal, ambiguous, active, candidate_id="not-reviewed")
    bound = bind(journal, ambiguous, active)
    _, snap, _, _ = ambiguous
    source = catalog(candidate("x", title="Game Two"), candidate("y", title="Game Two"))
    reviewed = review(snap, setup[-1], source)
    other = journal.flag(reviewed, snap, source, expected_revision=3, development_mode=True)
    second = opened(journal, other, 4)
    before = journal.path.read_bytes()
    with pytest.raises(ValueError, match="binding"):
        journal.bind_fixture_transfer(second.flag_id, second.session_id,
            bound.transfer.transfer_id, "x", reviewed, snap, source, expected_revision=5,
            confirmed=True, development_mode=True)
    with pytest.raises(ValueError, match="bound"):
        journal.record_fixture_transfer(second.flag_id, second.session_id,
            bound.transfer.transfer_id, "progress", expected_revision=5,
            received_bytes=10, total_bytes=None, development_mode=True)
    assert journal.path.read_bytes() == before


def test_stale_source_at_binding_and_close_before_start(journal, ambiguous):
    from uuid import uuid4
    active = opened(journal, flag(journal, ambiguous))
    _, snap, source, reviewed = ambiguous
    with pytest.raises(ValueError, match="changed"):
        journal.bind_fixture_transfer(active.flag_id, active.session_id, str(uuid4()), "a",
            reviewed, snap, replace(source, revision=2), expected_revision=2,
            confirmed=True, development_mode=True)
    deferred = journal.close_review(active.flag_id, active.session_id,
                                    expected_revision=2, development_mode=True)
    assert deferred.status == "deferred" and deferred.transfer is None
    with pytest.raises(ValueError, match="open session"):
        bind(journal, ambiguous, active, revision=3)


@pytest.fixture
def completed(journal, ambiguous):
    from game_archive_manager.library.fixture_acquisition_plan import GeneratedSourceArtifact
    from test_fixture_acquisition_plan import zipped
    _, snap, source, reviewed = ambiguous
    artifact = GeneratedSourceArtifact(source.source_id, source.revision, "a",
                                       zipped(("game.iso", b"generated")))
    active = bind(journal, ambiguous, opened(journal, flag(journal, ambiguous)),
                  total=len(artifact.payload))
    done = event(journal, active, "complete", 3, received_bytes=len(artifact.payload),
                 total_bytes=len(artifact.payload))
    return done, artifact


def verify(journal, ambiguous, completed, *, revision=4, **changes):
    from hashlib import sha256
    from test_fixture_acquisition_plan import STAGE, DEST
    _, snap, source, reviewed = ambiguous
    done, artifact = completed
    kwargs = dict(expected_sha256=sha256(artifact.payload).hexdigest(),
                  staging_volume_id=STAGE, destination_volume_id=DEST,
                  expected_revision=revision, writes_stopped=True, development_mode=True)
    kwargs.update(changes)
    return journal.verify_fixture_completion(done.flag_id, done.session_id,
        done.transfer.transfer_id, reviewed, snap, source, artifact, **kwargs)


def test_verified_intent_is_durable_and_idempotent(journal, ambiguous, completed):
    from hashlib import sha256
    from test_fixture_acquisition_plan import STAGE, DEST
    done, artifact = completed
    ready = verify(journal, ambiguous, completed)
    assert ready.status == "extraction_intent_ready" and not ready.needs_verification
    intent = ready.extraction_intent
    assert intent.transfer_id == done.transfer.transfer_id
    assert intent.archive_sha256 == sha256(artifact.payload).hexdigest()
    assert intent.archive_bytes == len(artifact.payload)
    assert intent.demand.job_id == "manual-extract-" + done.transfer.transfer_id
    assert intent.demand.download.volume_id == STAGE
    assert intent.demand.download.bytes_required == 0
    assert intent.demand.output.volume_id == intent.demand.scratch.volume_id == DEST
    assert intent.demand.output.bytes_required == intent.demand.scratch.bytes_required == len(b"generated")
    assert state(journal).revision == 5
    restored = DecisionJournal.reopen(journal.path, journal.store_id, development_mode=True)
    assert state(restored).flags == (ready,)
    assert verify(restored, ambiguous, completed, revision=5) == ready
    assert state(restored).revision == 5
    closed = restored.close_review(ready.flag_id, ready.session_id,
                                    expected_revision=5, development_mode=True)
    assert not closed.session_open and closed.extraction_intent == intent


def test_verification_requires_digest_and_stopped_write_attestation(journal, ambiguous, completed):
    before = journal.path.read_bytes()
    with pytest.raises(PermissionError):
        verify(journal, ambiguous, completed, writes_stopped=False)
    with pytest.raises(ValueError, match="digest"):
        verify(journal, ambiguous, completed, expected_sha256="0" * 64)
    assert journal.path.read_bytes() == before
    assert state(journal).flags[0].status == "verification_pending"


@pytest.mark.parametrize("changes", [
    {"candidate_id": "b"}, {"source_revision": 99}, {"source_id": "different"},
    {"payload": b"x"},
])
def test_verification_rejects_mismatched_artifact(journal, ambiguous, completed, changes):
    done, artifact = completed
    before = journal.path.read_bytes()
    with pytest.raises(ValueError, match="identity or byte count"):
        verify(journal, ambiguous, (done, replace(artifact, **changes)))
    assert journal.path.read_bytes() == before


def test_wrong_member_format_rejected_even_with_matching_size_and_hash(journal, ambiguous):
    from game_archive_manager.library.fixture_acquisition_plan import GeneratedSourceArtifact
    from test_fixture_acquisition_plan import zipped
    _, _, source, _ = ambiguous
    artifact = GeneratedSourceArtifact(source.source_id, source.revision, "a",
                                       zipped(("game.exe", b"generated")))
    active = bind(journal, ambiguous, opened(journal, flag(journal, ambiguous)),
                  total=len(artifact.payload))
    done = event(journal, active, "complete", 3, received_bytes=len(artifact.payload),
                 total_bytes=len(artifact.payload))
    before = journal.path.read_bytes()
    with pytest.raises(ValueError, match="formats"):
        verify(journal, ambiguous, (done, artifact))
    assert journal.path.read_bytes() == before


def test_duplicate_verification_with_changed_route_refused(journal, ambiguous, completed):
    from test_fixture_acquisition_plan import STAGE
    ready = verify(journal, ambiguous, completed)
    before = journal.path.read_bytes()
    with pytest.raises(ValueError, match="intent differs"):
        verify(journal, ambiguous, completed, revision=5, destination_volume_id=STAGE)
    assert journal.path.read_bytes() == before and state(journal).flags == (ready,)


from test_persistent_storage_reservations import store
from game_archive_manager.library.persistent_job_journal import PersistentJobJournal


@pytest.fixture
def job_queue(store):
    queue = PersistentJobJournal.create(store, development_mode=True)
    yield queue
    queue.close()


@pytest.fixture
def ready_intent(journal, ambiguous, completed):
    return verify(journal, ambiguous, completed)


def prepare_queue(journal, ready, queue, revision=5):
    return journal.prepare_fixture_queue(ready.flag_id, queue,
        expected_revision=revision, confirmed=True, development_mode=True)


def reconcile_queue(journal, ready, queue, revision=6):
    return journal.reconcile_fixture_queue(ready.flag_id, queue,
        expected_revision=revision, confirmed=True, development_mode=True)


def test_verified_intent_inserts_exactly_one_queued_job(journal, ready_intent, job_queue, store):
    before = store.store.path.read_bytes()
    prepared = prepare_queue(journal, ready_intent, job_queue)
    assert prepared.status == "extraction_queue_prepared"
    assert not job_queue.history()
    assert prepare_queue(journal, ready_intent, job_queue, 6) == prepared
    queued = reconcile_queue(journal, prepared, job_queue)
    assert queued.status == "extraction_queued"
    assert queued.queue_receipt.queue_revision == 1
    row, = job_queue.history()
    assert row.action == "queue" and row.record.kind == "extract"
    assert row.record.state == "queued"
    assert row.record.demand == ready_intent.extraction_intent.demand
    assert not store.outstanding and store.store.path.read_bytes() == before
    assert reconcile_queue(journal, queued, job_queue, 7) == queued
    assert len(job_queue.history()) == 1 and state(journal).revision == 7
    closed = journal.close_review(queued.flag_id, queued.session_id,
                                  expected_revision=7, development_mode=True)
    assert not closed.session_open and closed.queue_receipt == queued.queue_receipt


def test_recover_queue_commit_before_decision_ack(journal, ready_intent, job_queue, monkeypatch):
    prepared = prepare_queue(journal, ready_intent, job_queue)
    original = DecisionJournal._append
    def interrupted(self, db, state, flag_id, action, payload):
        if action == "ack_queue":
            raise RuntimeError("Generated interruption after job commit")
        return original(self, db, state, flag_id, action, payload)
    with monkeypatch.context() as patch:
        patch.setattr(DecisionJournal, "_append", interrupted)
        with pytest.raises(RuntimeError, match="after job commit"):
            reconcile_queue(journal, prepared, job_queue)
    assert state(journal).flags == (prepared,)
    assert len(job_queue.history()) == 1
    observation = journal.inspect_fixture_queue(prepared.flag_id, job_queue, development_mode=True)
    assert observation.status == "committed_awaiting_ack" and observation.requires_reconciliation
    assert observation.job.state == "queued" and observation.job_revision == 1
    assert state(journal).revision == 6
    restored = DecisionJournal.reopen(journal.path, journal.store_id, development_mode=True)
    with closing(PersistentJobJournal.open(job_queue.store, job_queue._reservations,
                                            development_mode=True)) as reopened_queue:
        result = reconcile_queue(restored, prepared, reopened_queue)
        assert result.status == "extraction_queued"
        assert len(reopened_queue.history()) == 1
    assert state(restored).revision == 7


@pytest.mark.parametrize("boundary", ("not_inserted", "open", "stale_decision", "stale_queue",
                                      "stale_ledger", "cancelled", "foreign", "valid"))
def test_existing_queue_acknowledgement_never_inserts_or_adopts(journal, ready_intent, job_queue, store, boundary):
    prepared = prepare_queue(journal, ready_intent, job_queue)
    demand = prepared.extraction_intent.demand
    if boundary != "not_inserted":
        initial = job_queue.preview_queue(demand, "extract", reason=module._queue_reason(journal.store_id, prepared))
        job_queue.confirm(initial, confirmed=True)
    if boundary not in ("open", "stale_decision"):
        prepared = journal.close_review(prepared.flag_id, prepared.session_id,
                                        expected_revision=6, development_mode=True)
    if boundary == "cancelled":
        job_queue.confirm(job_queue.preview_transition(demand.job_id, "cancel_queued",
                          reason="Generated test cancellation"), confirmed=True)
    reviewed = journal.inspect_fixture_queue(prepared.flag_id, job_queue, development_mode=True)
    evidence = job_queue._evidence()
    if boundary == "stale_decision":
        journal.close_review(prepared.flag_id, prepared.session_id, expected_revision=6, development_mode=True)
    elif boundary == "stale_queue":
        job_queue.confirm(job_queue.preview_queue(replace(demand, job_id="other-generated"),
                          "extract", reason="Unrelated generated queue event"), confirmed=True)
    elif boundary == "stale_ledger":
        from test_persistent_storage_reservations import admit
        assert admit(store).decision.admitted
    before = tuple(p.read_bytes() for p in (journal.path, job_queue.store.path, store.store.path))
    opts = {"development_mode": True, "confirmed": True}
    if boundary == "valid":
        with pytest.raises(PermissionError):
            journal.acknowledge_existing_fixture_queue(prepared.flag_id, job_queue, reviewed, evidence,
                                                      development_mode=True)
        after = journal.acknowledge_existing_fixture_queue(prepared.flag_id, job_queue, reviewed, evidence, **opts)
        assert after.status == "extraction_queued" and not after.session_open
        assert state(journal).revision == reviewed.decision_revision + 1
        assert job_queue._evidence() == evidence
        assert journal.path.read_bytes() != before[0]
        with pytest.raises(ValueError):
            journal.acknowledge_existing_fixture_queue(prepared.flag_id, job_queue, reviewed, evidence, **opts)
        assert (job_queue.store.path.read_bytes(), store.store.path.read_bytes()) == before[1:]
    else:
        if boundary == "foreign":
            with closing(PersistentJobJournal.create(store, development_mode=True)) as other:
                with pytest.raises(ValueError):
                    journal.acknowledge_existing_fixture_queue(prepared.flag_id, other, reviewed, evidence, **opts)
                assert not other.history()
        else:
            with pytest.raises(ValueError):
                journal.acknowledge_existing_fixture_queue(prepared.flag_id, job_queue, reviewed, evidence, **opts)
        assert tuple(p.read_bytes() for p in (journal.path, job_queue.store.path, store.store.path)) == before


def test_queue_binding_cannot_be_redirected(journal, ready_intent, job_queue, store):
    prepared = prepare_queue(journal, ready_intent, job_queue)
    with closing(PersistentJobJournal.create(store, development_mode=True)) as other:
        with pytest.raises(ValueError, match="different queue"):
            prepare_queue(journal, prepared, other, 6)
        with pytest.raises(ValueError, match="bound queue"):
            reconcile_queue(journal, prepared, other)
        assert not other.history() and not job_queue.history()
    assert state(journal).flags == (prepared,)


@pytest.mark.parametrize("before_preparation", [True, False])
def test_conflicting_job_not_adopted(journal, ready_intent, job_queue, before_preparation):
    if not before_preparation:
        prepare_queue(journal, ready_intent, job_queue)
    job_queue.confirm(job_queue.preview_queue(ready_intent.extraction_intent.demand,
        "extract", reason="Unrelated fixture job"), confirmed=True)
    before = journal.path.read_bytes()
    if before_preparation:
        with pytest.raises(ValueError, match="already exists"):
            prepare_queue(journal, ready_intent, job_queue)
    else:
        with pytest.raises(ValueError, match="conflicts"):
            reconcile_queue(journal, ready_intent, job_queue)
    assert journal.path.read_bytes() == before
    assert len(job_queue.history()) == 1


def test_queue_confirmation_and_stale_revision_required(journal, ready_intent, job_queue):
    with pytest.raises(PermissionError):
        journal.prepare_fixture_queue(ready_intent.flag_id, job_queue,
            expected_revision=5, development_mode=True)
    with pytest.raises(ValueError, match="prepared"):
        reconcile_queue(journal, ready_intent, job_queue, 5)
    prepared = prepare_queue(journal, ready_intent, job_queue)
    with pytest.raises(PermissionError):
        journal.reconcile_fixture_queue(prepared.flag_id, job_queue,
            expected_revision=6, development_mode=True)
    with pytest.raises(ValueError, match="history changed"):
        reconcile_queue(journal, prepared, job_queue, 5)
    assert not job_queue.history()
    assert state(journal).revision == 6


def test_reconciliation_never_requeues_cancelled_job(journal, ready_intent, job_queue):
    prepared = prepare_queue(journal, ready_intent, job_queue)
    queued = reconcile_queue(journal, prepared, job_queue)
    job_queue.confirm(job_queue.preview_transition(ready_intent.extraction_intent.demand.job_id,
        "cancel_queued", reason="Generated cancellation"), confirmed=True)
    assert reconcile_queue(journal, queued, job_queue, 7) == queued
    assert len(job_queue.history()) == 2
    assert job_queue.jobs[0].state == "cancelled"
    observed = journal.inspect_fixture_queue(queued.flag_id, job_queue, development_mode=True)
    assert observed.status == "acknowledged" and observed.job.state == "cancelled"
    assert observed.job_revision == 2 and not observed.requires_reconciliation



def test_inspection_is_read_only_and_distinguishes_prepared_from_queued(journal, ready_intent, job_queue, store):
    prepared = prepare_queue(journal, ready_intent, job_queue)
    paths = (journal.path, job_queue.store.path, store.store.path)
    before = tuple(p.read_bytes() for p in paths)
    observed = journal.inspect_fixture_queue(prepared.flag_id, job_queue, development_mode=True)
    assert observed.status == "not_inserted" and observed.job is None
    assert observed.decision_revision == 6 and observed.job_revision == 0
    assert tuple(p.read_bytes() for p in paths) == before
    queued = reconcile_queue(journal, prepared, job_queue)
    before = tuple(p.read_bytes() for p in paths)
    observed = journal.inspect_fixture_queue(queued.flag_id, job_queue, development_mode=True)
    assert observed.status == "acknowledged" and observed.job.state == "queued"
    assert observed.decision_revision == 7 and observed.job_revision == 1
    assert observed.binding == queued.queue_binding
    assert tuple(p.read_bytes() for p in paths) == before


def test_inspection_rejects_foreign_queue_and_conflicting_identity(journal, ready_intent, job_queue, store):
    prepared = prepare_queue(journal, ready_intent, job_queue)
    with closing(PersistentJobJournal.create(store, development_mode=True)) as foreign:
        with pytest.raises(ValueError, match="bound queue"):
            journal.inspect_fixture_queue(prepared.flag_id, foreign, development_mode=True)
    job_queue.confirm(job_queue.preview_queue(ready_intent.extraction_intent.demand,
        "extract", reason="Unrelated fixture job"), confirmed=True)
    with pytest.raises(ValueError, match="conflicts"):
        journal.inspect_fixture_queue(prepared.flag_id, job_queue, development_mode=True)


def test_inspection_requires_explicit_opt_in_and_detects_changed_history(journal, ready_intent, job_queue, monkeypatch):
    prepared = prepare_queue(journal, ready_intent, job_queue)
    with pytest.raises(PermissionError):
        journal.inspect_fixture_queue(prepared.flag_id, job_queue)
    original = job_queue.history
    calls = 0

    def changed():
        nonlocal calls
        calls += 1
        history = original()
        if calls == 3:
            return (*history, object())
        return history

    monkeypatch.setattr(job_queue, "history", changed)
    before = journal.path.read_bytes()
    with pytest.raises(ValueError, match="history changed"):
        journal.inspect_fixture_queue(prepared.flag_id, job_queue, development_mode=True)
    assert journal.path.read_bytes() == before


@pytest.mark.parametrize("new_candidates,reason", [
    ((candidate("a", title="Game One"),), "unique_candidate"),
    ((), "no_eligible_candidate"),
    ((candidate("x", title="Game One"), candidate("y", title="Old Game")), "ambiguous_best_rank"),
])
def test_explicit_refresh_preserves_deferred_flag_and_never_starts_transfer(journal, ambiguous,
        new_candidates, reason):
    _, snap, _, _ = ambiguous
    active = opened(journal, flag(journal, ambiguous))
    deferred = journal.close_review(active.flag_id, active.session_id,
                                    expected_revision=2, development_mode=True)
    source = catalog(*new_candidates, revision=2)
    reviewed = review(snap, deferred.context.version_id, source)
    result = journal.refresh_fixture_review(deferred.flag_id, reviewed, snap, source,
                 expected_revision=3, confirmed=True, development_mode=True)
    assert result.flag_id == deferred.flag_id and result.status == "deferred"
    assert result.context.reason == reason and result.context.source_revision == 2
    assert result.transfer is None and result.session_id is None
    assert state(journal).excluded_version_ids == (deferred.context.version_id,)
    restored = DecisionJournal.reopen(journal.path, journal.store_id, development_mode=True)
    assert state(restored).flags == (result,)
    with closing(sqlite3.connect(journal.path.as_uri() + "?mode=ro", uri=True)) as db:
        events = db.execute("SELECT action,payload FROM decision_events ORDER BY revision").fetchall()
    assert [action for action, _ in events] == ["flag", "open", "defer", "refresh"]
    assert json.loads(events[0][1])["source_revision"] == 1


def test_refresh_open_session_invalidates_old_session_and_requires_new_choice(journal, ambiguous):
    _, snap, _, _ = ambiguous
    active = opened(journal, flag(journal, ambiguous))
    source = catalog(candidate("new", title="Game One"), revision=2)
    reviewed = review(snap, active.context.version_id, source)
    changed = journal.refresh_fixture_review(active.flag_id, reviewed, snap, source,
                  expected_revision=2, confirmed=True, development_mode=True)
    assert changed.status == "needs_review" and not changed.session_open
    with pytest.raises(ValueError, match="open session"):
        bind(journal, (None, snap, source, reviewed), active, candidate_id="new", revision=3)
    reopened = opened(journal, changed, 3)
    assert reopened.session_id != active.session_id
    bound = bind(journal, (None, snap, source, reviewed), reopened, candidate_id="new", revision=4)
    assert bound.status == "transferring" and bound.transfer.candidate_id == "new"


def test_refresh_rejects_stale_revision_and_active_transfer(journal, ambiguous):
    _, snap, source, reviewed = ambiguous
    active = opened(journal, flag(journal, ambiguous))
    with pytest.raises(PermissionError):
        journal.refresh_fixture_review(active.flag_id, reviewed, snap, source,
                                       expected_revision=2, development_mode=True)
    with pytest.raises(ValueError, match="history changed"):
        journal.refresh_fixture_review(active.flag_id, reviewed, snap, source,
                   expected_revision=1, confirmed=True, development_mode=True)
    assert journal.refresh_fixture_review(active.flag_id, reviewed, snap, source,
               expected_revision=2, confirmed=True, development_mode=True) == active
    bound = bind(journal, ambiguous, active)
    newer = replace(source, revision=2)
    updated = review(snap, active.context.version_id, newer)
    before = journal.path.read_bytes()
    with pytest.raises(ValueError, match="unbound"):
        journal.refresh_fixture_review(bound.flag_id, updated, snap, newer,
                 expected_revision=3, confirmed=True, development_mode=True)
    assert journal.path.read_bytes() == before


def test_pending_projection_excludes_deferred_and_keeps_other_games(journal, ambiguous, setup):
    path, snap, _, _ = ambiguous
    active = opened(journal, flag(journal, ambiguous))
    deferred = journal.close_review(active.flag_id, active.session_id,
                                    expected_revision=2, development_mode=True)
    before = (path.read_bytes(), journal.path.read_bytes())
    result = journal.inspect_pending_decisions(snap, development_mode=True)
    rows = {row.pending.version.version_id: row for row in result.rows}
    assert result.decision_revision == 3 and result.platform == "ps2"
    assert rows[deferred.context.version_id].flag == deferred
    assert rows[deferred.context.version_id].status == "manual_decision"
    assert result.automatic_review_version_ids == (setup[-1],)
    assert not result.unmatched_flags
    assert (path.read_bytes(), journal.path.read_bytes()) == before


def test_pending_projection_retains_flag_after_historical_verification(journal, ambiguous):
    path, _, _, _ = ambiguous
    f = flag(journal, ambiguous)
    DigitalArchive(path).mark_imported_verified(f.context.version_id)
    result = journal.inspect_pending_decisions(capture(path), development_mode=True)
    row = next(row for row in result.rows if row.flag == f)
    assert row.status == "flagged_not_pending"
    assert row.pending.status == "historical_verified_imported"
    assert f.context.version_id not in result.automatic_review_version_ids
    assert state(journal).revision == 1


def test_pending_projection_detects_changed_title_and_missing_version(journal, ambiguous):
    from test_archive_match_catalog import execute
    path, _, _, _ = ambiguous
    f = flag(journal, ambiguous)
    execute(path, "UPDATE games SET title=? WHERE id=?", ("Renamed Game", f.context.game_id))
    snapshot = capture(path)
    result = journal.inspect_pending_decisions(snapshot, development_mode=True)
    row = next(row for row in result.rows if row.flag == f)
    assert row.status == "decision_identity_changed"
    assert f.context.version_id not in result.automatic_review_version_ids
    # A supplied historical snapshot without the flagged row retains the flag.
    reduced = replace(snapshot, rows=tuple(r for r in snapshot.rows
                                          if r.version.version_id != f.context.version_id))
    assert journal.inspect_pending_decisions(reduced, development_mode=True).unmatched_flags == (f,)


def test_pending_projection_requires_explicit_opt_in_and_console_consistency(journal, ambiguous):
    path, snap, _, _ = ambiguous
    f = flag(journal, ambiguous)
    with pytest.raises(PermissionError):
        journal.inspect_pending_decisions(snap)
    with pytest.raises(ValueError, match="console mismatch"):
        journal.inspect_pending_decisions(replace(snap, platform="PSP"), development_mode=True)
    other = journal.inspect_pending_decisions(capture(path, "PSP"), development_mode=True)
    assert not other.unmatched_flags and all(row.flag is None for row in other.rows)
    assert f.context.version_id not in other.automatic_review_version_ids


def test_recover_unbound_window_after_restart_is_not_user_deferral(journal, ambiguous):
    active = opened(journal, flag(journal, ambiguous))
    restored = DecisionJournal.reopen(journal.path, journal.store_id, development_mode=True)
    recovered = restored.recover_fixture_session(active.flag_id, active.session_id,
        expected_revision=2, window_absent=True, development_mode=True)
    assert recovered.status == "needs_review" and not recovered.session_open
    assert recovered.context == active.context and recovered.session_id is None
    assert recovered.flag_id == active.flag_id
    assert state(restored).excluded_version_ids == (active.context.version_id,)
    reopened = opened(restored, recovered, 3)
    assert reopened.session_id != active.session_id
    with pytest.raises(ValueError, match="open session"):
        bind(restored, ambiguous, active, revision=4)


def test_recover_bound_window_preserves_transfer_and_historical_progress(journal, ambiguous):
    active = bind(journal, ambiguous, opened(journal, flag(journal, ambiguous)), total=100)
    progress = event(journal, active, "progress", 3, received_bytes=40, total_bytes=100)
    restored = DecisionJournal.reopen(journal.path, journal.store_id, development_mode=True)
    recovered = restored.recover_fixture_session(active.flag_id, active.session_id,
        expected_revision=4, window_absent=True, development_mode=True)
    assert recovered.status == "transferring" and not recovered.session_open
    assert recovered.session_id == active.session_id and recovered.transfer == progress.transfer
    assert recovered.extraction_intent is None and recovered.queue_receipt is None
    assert state(restored).flags == (recovered,)
    with pytest.raises(ValueError, match="available"):
        opened(restored, recovered, 5)


def test_recovery_refuses_unattested_stale_or_wrong_session(journal, ambiguous):
    active = opened(journal, flag(journal, ambiguous))
    before = journal.path.read_bytes()
    with pytest.raises(PermissionError):
        journal.recover_fixture_session(active.flag_id, active.session_id,
                                        expected_revision=2, development_mode=True)
    with pytest.raises(ValueError, match="history changed"):
        journal.recover_fixture_session(active.flag_id, active.session_id,
            expected_revision=1, window_absent=True, development_mode=True)
    with pytest.raises(ValueError, match="recorded open"):
        journal.recover_fixture_session(active.flag_id, active.flag_id,
            expected_revision=2, window_absent=True, development_mode=True)
    assert journal.path.read_bytes() == before


def test_recovery_does_not_change_deferred_choice(journal, ambiguous):
    active = opened(journal, flag(journal, ambiguous))
    deferred = journal.close_review(active.flag_id, active.session_id,
                                    expected_revision=2, development_mode=True)
    with pytest.raises(ValueError, match="recorded open"):
        journal.recover_fixture_session(active.flag_id, active.session_id,
            expected_revision=3, window_absent=True, development_mode=True)
    assert state(journal).flags == (deferred,)
    assert state(journal).revision == 3


@pytest.fixture
def planned_transfer(journal, ambiguous):
    from uuid import uuid4
    from game_archive_manager.library.fixture_acquisition_plan import GeneratedSourceArtifact
    from test_fixture_acquisition_plan import zipped, STAGE, DEST
    _, snap, source, reviewed = ambiguous
    active = opened(journal, flag(journal, ambiguous))
    artifact = GeneratedSourceArtifact(source.source_id, source.revision, "a",
                                       zipped(("game.iso", b"generated")))
    preview = journal.preview_fixture_transfer(active.flag_id, active.session_id,
        str(uuid4()), "a", reviewed, snap, source, artifact,
        staging_volume_id=STAGE, destination_volume_id=DEST, expected_revision=2,
        development_mode=True)
    return active, artifact, preview


def bind_preview(journal, ambiguous, planned_transfer, **changes):
    from test_fixture_acquisition_plan import STAGE, DEST
    _, snap, source, reviewed = ambiguous
    _, artifact, preview = planned_transfer
    kwargs = dict(staging_volume_id=STAGE, destination_volume_id=DEST,
                  confirmed=True, development_mode=True)
    kwargs.update(changes)
    return journal.bind_planned_fixture_transfer(preview, reviewed, snap, source,
                                                artifact, **kwargs)


def test_planned_transfer_budgets_and_durable_bound_route(journal, ambiguous, planned_transfer, job_queue):
    from test_fixture_acquisition_plan import STAGE, DEST
    active, artifact, preview = planned_transfer
    path, snap, source, reviewed = ambiguous
    original_library = path.read_bytes()
    assert preview.decision_store_id == journal.store_id and preview.decision_revision == 2
    assert state(journal).flags == (active,) and not job_queue.history()
    before = journal.path.read_bytes()
    assert journal.preview_fixture_transfer(active.flag_id, active.session_id,
        preview.planned_intent.transfer_id, "a", reviewed, snap, source, artifact,
        staging_volume_id=STAGE, destination_volume_id=DEST, expected_revision=2,
        development_mode=True) == preview
    assert journal.path.read_bytes() == before
    packed = len(artifact.payload)
    assert dict(preview.combined_budgets) == {STAGE: 2 * packed, DEST: 2 * len(b"generated")}
    bound = bind_preview(journal, ambiguous, planned_transfer)
    assert bound.transfer.planned_intent == preview.planned_intent
    assert bound.transfer.received_bytes == 0 and bound.transfer.total_bytes == packed
    assert bound.status == "transferring" and bound.extraction_intent is None
    assert bound.transfer.percent == 0 and not job_queue.history()
    with pytest.raises(ValueError, match="verified extraction intent"):
        prepare_queue(journal, bound, job_queue, revision=3)
    assert not job_queue.history() and state(journal).revision == 3
    restored = DecisionJournal.reopen(journal.path, journal.store_id, development_mode=True)
    assert state(restored).flags == (bound,)
    closed = restored.close_review(bound.flag_id, bound.session_id,
                                   expected_revision=3, development_mode=True)
    assert closed.transfer.planned_intent == preview.planned_intent
    done = event(restored, closed, "complete", 4, received_bytes=packed, total_bytes=packed)
    verified = verify(restored, ambiguous, (done, artifact), revision=5)
    assert verified.extraction_intent == preview.planned_intent
    prepared = prepare_queue(restored, verified, job_queue, revision=6)
    queued = reconcile_queue(restored, prepared, job_queue, revision=7)
    assert queued.status == "extraction_queued"
    assert len(job_queue.history()) == 1
    assert job_queue.history()[0].record.demand == preview.extraction_demand
    assert path.read_bytes() == original_library


def test_same_volume_planned_transfer_combines_all_budgets(journal, ambiguous, planned_transfer):
    from test_fixture_acquisition_plan import STAGE
    active, artifact, preview = planned_transfer
    _, snap, source, reviewed = ambiguous
    proposed = journal.preview_fixture_transfer(active.flag_id, active.session_id,
        preview.planned_intent.transfer_id, "a", reviewed, snap, source, artifact,
        staging_volume_id=STAGE, destination_volume_id=STAGE, expected_revision=2,
        development_mode=True)
    assert proposed.combined_budgets == ((STAGE, 2 * (len(artifact.payload) + len(b"generated"))),)
    assert state(journal).revision == 2


@pytest.mark.parametrize("change", ["unconfirmed", "route", "artifact", "source", "foreign"])
def test_planned_transfer_rechecks_exact_review(journal, ambiguous, planned_transfer, change):
    from test_fixture_acquisition_plan import STAGE, DEST, zipped
    _, snap, source, reviewed = ambiguous
    _, artifact, preview = planned_transfer
    before = journal.path.read_bytes()
    kwargs = dict(staging_volume_id=STAGE, destination_volume_id=DEST,
                  confirmed=True, development_mode=True)
    if change == "unconfirmed":
        kwargs["confirmed"] = False
    elif change == "route":
        kwargs["destination_volume_id"] = STAGE
    elif change == "artifact":
        artifact = replace(artifact, payload=zipped(("game.iso", b"different")))
    elif change == "source":
        source = replace(source, revision=source.revision + 1)
    else:
        preview = replace(preview, decision_store_id=preview.flag_id)
    with pytest.raises(PermissionError if change == "unconfirmed" else ValueError):
        journal.bind_planned_fixture_transfer(preview, reviewed, snap, source, artifact, **kwargs)
    assert journal.path.read_bytes() == before and state(journal).revision == 2


def test_planned_transfer_cannot_bind_after_deferral(journal, ambiguous, planned_transfer):
    active, _, _ = planned_transfer
    journal.close_review(active.flag_id, active.session_id, expected_revision=2, development_mode=True)
    before = journal.path.read_bytes()
    with pytest.raises(ValueError, match="history changed"):
        bind_preview(journal, ambiguous, planned_transfer)
    assert journal.path.read_bytes() == before
    assert state(journal).flags[0].status == "deferred"


@pytest.mark.parametrize("change", ["candidate", "revision", "format", "empty"])
def test_planned_transfer_rejects_unproven_fixture(journal, ambiguous, planned_transfer, change):
    from test_fixture_acquisition_plan import STAGE, DEST, zipped
    active, artifact, preview = planned_transfer
    _, snap, source, reviewed = ambiguous
    if change == "candidate":
        artifact = replace(artifact, candidate_id="b")
    elif change == "revision":
        artifact = replace(artifact, source_revision=source.revision + 1)
    elif change == "format":
        artifact = replace(artifact, payload=zipped(("game.exe", b"generated")))
    else:
        artifact = replace(artifact, payload=zipped(("game.iso", b"")))
    before = journal.path.read_bytes()
    with pytest.raises(ValueError):
        journal.preview_fixture_transfer(active.flag_id, active.session_id,
            preview.planned_intent.transfer_id, "a", reviewed, snap, source, artifact,
            staging_volume_id=STAGE, destination_volume_id=DEST, expected_revision=2,
            development_mode=True)
    assert journal.path.read_bytes() == before


@pytest.mark.parametrize("change", ["route", "bytes"])
def test_planned_completion_cannot_change_route_or_artifact(journal, ambiguous, planned_transfer, change):
    from test_fixture_acquisition_plan import STAGE, zipped
    _, artifact, preview = planned_transfer
    bound = bind_preview(journal, ambiguous, planned_transfer)
    packed = len(artifact.payload)
    done = event(journal, bound, "complete", 3, received_bytes=packed, total_bytes=packed)
    before = journal.path.read_bytes()
    kwargs = {}
    if change == "route":
        kwargs["destination_volume_id"] = STAGE
    else:
        artifact = replace(artifact, payload=zipped(("game.iso", b"changed!!")))
        assert len(artifact.payload) == packed  # same packed length but differing hash
    with pytest.raises(ValueError, match="bound transfer plan"):
        verify(journal, ambiguous, (done, artifact), **kwargs)
    assert journal.path.read_bytes() == before
    assert state(journal).flags[0].status == "verification_pending"


def test_malformed_persisted_planned_transfer_refused(journal, planned_transfer):
    from dataclasses import asdict
    active, _, preview = planned_transfer
    plan = preview.planned_intent
    forged = dict(session_id=active.session_id, transfer_id=plan.transfer_id,
                  candidate_id="a", total_bytes=plan.archive_bytes + 1,
                  intent=asdict(plan))
    with closing(sqlite3.connect(journal.path)) as db, db:
        db.execute("INSERT INTO decision_events VALUES (3,?,?,?)",
                   (active.flag_id, "bind_planned", module._json(forged)))
    with pytest.raises(ValueError, match="persisted extraction intent"):
        DecisionJournal.reopen(journal.path, journal.store_id, development_mode=True)


def capacity_fixture(plan, *, stage_free=1000, dest_free=1000, complete=True,
                     stage_current=True, dest_current=True):
    from game_archive_manager.library.drive_identity import VolumeObservation, VolumeSnapshot, reconcile_volumes
    from game_archive_manager.library.storage_reservation import CapacityScope, CapacityReading, CapacityEvidence
    from test_fixture_acquisition_plan import STAGE, DEST
    observations = []
    if stage_current:
        observations.append(VolumeObservation(STAGE, ("D:\\",)))
    if dest_current:
        observations.append(VolumeObservation(DEST, ("E:\\",)))
    view = reconcile_volumes((), VolumeSnapshot(tuple(observations), complete))
    evidence = (CapacityEvidence(CapacityScope(STAGE, "D:\\"), CapacityReading(stage_free, stage_free), None),
                CapacityEvidence(CapacityScope(DEST, "E:\\"), CapacityReading(dest_free, dest_free), None))
    return view, evidence


def inspect_capacity(journal, ambiguous, planned_transfer, store, view, evidence, **changes):
    from test_fixture_acquisition_plan import STAGE, DEST
    _, snap, source, reviewed = ambiguous
    _, artifact, preview = planned_transfer
    kwargs = dict(staging_volume_id=STAGE, destination_volume_id=DEST, development_mode=True)
    kwargs.update(changes)
    return journal.review_fixture_transfer_capacity(preview, reviewed, snap, source, artifact,
                                                   store, view, evidence, **kwargs)


def test_transfer_capacity_review_fits_without_writes_or_admission(journal, ambiguous, planned_transfer, store):
    _, _, preview = planned_transfer
    view, evidence = capacity_fixture(preview)
    before = (journal.path.read_bytes(), store.store.path.read_bytes())
    result = inspect_capacity(journal, ambiguous, planned_transfer, store, view, evidence)
    assert result.status == "advisory_fits" and result.preview == preview
    assert result.reservation_store_id == store.store.store_id and result.reservation_revision == 0
    assert all(row.status == "fits" for row in result.volumes)
    assert dict((row.volume_id, row.required_bytes) for row in result.volumes) == dict(preview.combined_budgets)
    assert not store.history() and not store.outstanding
    assert before == (journal.path.read_bytes(), store.store.path.read_bytes())
    assert state(journal).revision == 2


@pytest.mark.parametrize("scenario,status", [
    ("space", "deferred_insufficient_space"),
    ("offline", "deferred_capacity_unknown"),
    ("incomplete", "deferred_capacity_unknown"),
    ("missing_sample", "deferred_capacity_unknown"),
    ("wrong_root", "deferred_capacity_unknown"),
])
def test_transfer_capacity_review_refuses_inadequate_evidence(journal, ambiguous, planned_transfer, store, scenario, status):
    from game_archive_manager.library.storage_reservation import CapacityScope
    from test_fixture_acquisition_plan import STAGE
    _, _, preview = planned_transfer
    view, evidence = capacity_fixture(preview, stage_free=1 if scenario == "space" else 1000,
        stage_current=scenario != "offline", complete=scenario != "incomplete")
    if scenario == "missing_sample":
        evidence = evidence[1:]
    if scenario == "wrong_root":
        evidence = (replace(evidence[0], scope=CapacityScope(STAGE, "X:\\")), evidence[1])
    before = (journal.path.read_bytes(), store.store.path.read_bytes())
    result = inspect_capacity(journal, ambiguous, planned_transfer, store, view, evidence)
    assert result.status == status
    assert before == (journal.path.read_bytes(), store.store.path.read_bytes())
    assert not store.outstanding


@pytest.mark.parametrize("same_job", [False, True])
def test_transfer_capacity_review_accounts_for_existing_claim(journal, ambiguous, planned_transfer, store, same_job):
    from game_archive_manager.library.storage_reservation import StorageDemand, ByteBudget
    from test_fixture_acquisition_plan import STAGE, DEST
    _, _, preview = planned_transfer
    view, evidence = capacity_fixture(preview, stage_free=400)
    demand = StorageDemand(preview.download_demand.job_id if same_job else "unrelated-fixture",
        ByteBudget(STAGE, 200), ByteBudget(STAGE, 0), ByteBudget(DEST, 0))
    class FixtureProvider:
        def root_volume_id(self, root):
            assert root == "D:\\"
            return STAGE
        def capacity(self, root):
            assert root == "D:\\"
            return evidence[0].reading
    admitted = store.confirm_admission(store.preview_admission(demand, (evidence[0].scope,)),
        view=view, provider=FixtureProvider(), capacity_authorized=True, confirmed=True)
    assert admitted.decision.admitted
    before = (journal.path.read_bytes(), store.store.path.read_bytes())
    if same_job:
        with pytest.raises(ValueError, match="outstanding claim"):
            inspect_capacity(journal, ambiguous, planned_transfer, store, view, evidence)
    else:
        result = inspect_capacity(journal, ambiguous, planned_transfer, store, view, evidence)
        row = next(r for r in result.volumes if r.volume_id == STAGE)
        assert result.reservation_revision == 1 and row.reserved_bytes == 200
        assert row.available_for_job_bytes == 190 and row.shortfall_bytes > 0
        assert result.status == "deferred_insufficient_space"
    assert before == (journal.path.read_bytes(), store.store.path.read_bytes())
    assert len(store.outstanding) == 1


def test_capacity_review_refuses_stale_plan_and_invalid_samples(journal, ambiguous, planned_transfer, store):
    active, _, preview = planned_transfer
    view, evidence = capacity_fixture(preview)
    before = store.store.path.read_bytes()
    with pytest.raises(ValueError):
        inspect_capacity(journal, ambiguous, planned_transfer, store, view, (evidence[0], evidence[0]))
    with pytest.raises(ValueError, match="Invalid supplied"):
        inspect_capacity(journal, ambiguous, planned_transfer, store, view,
                         (replace(evidence[0], reason="contradiction"), evidence[1]))
    journal.close_review(active.flag_id, active.session_id, expected_revision=2, development_mode=True)
    with pytest.raises(ValueError, match="history changed"):
        inspect_capacity(journal, ambiguous, planned_transfer, store, view, evidence)
    assert store.store.path.read_bytes() == before and not store.outstanding
