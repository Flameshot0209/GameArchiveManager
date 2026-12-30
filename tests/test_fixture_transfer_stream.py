"""Durable generated callback correlation; discoverable by pytest or unittest."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory, mkdtemp
from threading import Barrier
import unittest
from unittest.mock import patch
from uuid import uuid4
import zipfile

from game_archive_manager.library import decision_journal as module
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.decision_journal import DecisionJournal, FixtureTransferSignal
from game_archive_manager.library.fixture_acquisition_plan import GeneratedSourceArtifact
from game_archive_manager.library.manual_decision_review import ManualDecisionReview
from game_archive_manager.library.pending_download_review import read_pending_snapshot
from game_archive_manager.library.persistent_job_journal import PersistentJobJournal
from game_archive_manager.library.persistent_storage_reservations import PersistentStorageReservations
from game_archive_manager.library.source_adapter import FixtureSourceCatalog, review_fixture_source
from game_archive_manager.library.source_selection import SourceCandidate, SourcePolicy, SourceRequest

STAGE = "01234567-89ab-4cde-8012-3456789abcde"
DEST = "11234567-89ab-4cde-8012-3456789abcde"
ROUTE = dict(staging_volume_id=STAGE, destination_volume_id=DEST)
DEV = dict(development_mode=True)


class FixtureTransferStreamTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory(prefix="gam-stream-tests-")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.path = self.root / "generated.sqlite3"
        lib = LibraryDatabase(self.path)
        lib.initialize()
        self.titles = ("Generated One", "Generated Two")
        self.versions = tuple(lib.list_versions(lib.create_game(title, "PS2"))[0]["id"]
                              for title in self.titles)
        DigitalArchive(self.path).initialize()
        self.original_library = self.path.read_bytes()
        self.pending = read_pending_snapshot(self.path, platform="PS2", **DEV)
        self.policy = SourcePolicy("fixture-source", "PS2", ("English",), ("USA",),
                                   (".zip",), ((".iso",),))
        candidates = tuple(SourceCandidate(f"candidate-{i}-{j}", self.policy.source_id, "PS2",
            title, "", "", "", ("English",), "USA", ".zip", (".iso",))
                           for i, title in enumerate(self.titles) for j in range(2))
        self.source = FixtureSourceCatalog(self.policy.source_id, 1, candidates)
        with patch.object(module, "mkdtemp", lambda *, prefix: mkdtemp(prefix=prefix, dir=self.root)):
            self.journal = DecisionJournal.create(**DEV)
        self.controller = ManualDecisionReview(self.journal, **DEV)
        self.flag_ids = []
        self.reviews = []
        for version in self.versions:
            reviewed = review_fixture_source(self.pending, SourceRequest(version), self.policy, self.source, **DEV)
            self.reviews.append(reviewed)
            flag = self.journal.flag(reviewed, self.pending, self.source,
                                     expected_revision=self.state().revision, **DEV)
            self.flag_ids.append(flag.flag_id)
        output = BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("fixture.iso", b"generated fixture")
        self.payload = output.getvalue()

    def state(self):
        return self.journal.snapshot(**DEV)

    def row(self, index=0):
        return next(row for row in self.controller.capture().rows if row.flag.flag_id == self.flag_ids[index])

    def bound(self, index=0, *, register=True):
        row = self.controller.open_saved_search(self.row(index), confirmed=True)
        candidate = self.controller.choose_candidate(row, f"candidate-{index}-1")
        artifact = GeneratedSourceArtifact(self.source.source_id, self.source.revision,
                                           candidate.candidate.candidate_id, self.payload)
        plan = self.controller.plan_choice(candidate, self.pending, self.source, artifact, str(uuid4()), **ROUTE)
        bound = self.controller.bind_planned_choice(plan, self.pending, self.source, artifact,
                                                   confirmed=True, **ROUTE)
        return (self.controller.attach_fixture_stream(bound, confirmed=True) if register else bound), artifact

    def signal(self, row, sequence=1, action="progress", received=1, total=None):
        return FixtureTransferSignal(row.flag.transfer.stream.identity, sequence, action, received,
                                     len(self.payload) if total is None and action in ("progress", "complete") else total)

    def record(self, signal, revision=None):
        return self.journal.record_fixture_stream_signal(signal,
            expected_revision=self.state().revision if revision is None else revision, **DEV)

    def assert_refused(self, fn, exception=ValueError):
        before = self.journal.path.read_bytes()
        state = self.state()
        with self.assertRaises(exception):
            fn()
        self.assertEqual(before, self.journal.path.read_bytes())
        self.assertEqual(state, self.state())

    def test_registration_is_explicit_exact_and_one_per_planned_transfer(self):
        row, _ = self.bound(register=False)
        self.assert_refused(lambda: self.controller.attach_fixture_stream(row), PermissionError)
        self.assert_refused(lambda: self.controller.attach_fixture_stream(replace(row, revision=0), confirmed=True))
        attached = self.controller.attach_fixture_stream(row, confirmed=True)
        stream = attached.flag.transfer.stream
        self.assertEqual(stream.last_sequence, 0)
        self.assertIn("no signal recorded", attached.historical_progress)
        self.record(self.signal(attached))
        self.assertIn("fixture signal 1: progress", self.row().historical_progress)
        attached = self.row()
        self.assertEqual(stream.identity.decision_store_id, self.journal.store_id)
        self.assertEqual(stream.identity.flag_id, row.flag.flag_id)
        self.assertEqual(stream.identity.session_id, row.flag.session_id)
        self.assertEqual(stream.identity.transfer_id, row.flag.transfer.transfer_id)
        self.assertEqual(stream.identity.candidate_id, row.flag.transfer.candidate_id)
        self.assert_refused(lambda: self.controller.attach_fixture_stream(attached, confirmed=True))

    def test_registration_refuses_unplanned_or_closed_transfer(self):
        row = self.controller.open_saved_search(self.row(), confirmed=True)
        self.journal.bind_fixture_transfer(row.flag.flag_id, row.flag.session_id, str(uuid4()),
            "candidate-0-1", self.reviews[0], self.pending, self.source,
            expected_revision=row.revision, confirmed=True, **DEV)
        self.assert_refused(lambda: self.controller.attach_fixture_stream(self.row(), confirmed=True))
        bound, _ = self.bound(1, register=False)
        closed = self.controller.close_saved_search(bound, confirmed=True)
        self.assert_refused(lambda: self.controller.attach_fixture_stream(closed, confirmed=True))

    def test_stream_rejects_every_changed_identity_field(self):
        row, _ = self.bound()
        signal = self.signal(row)
        for field in ("decision_store_id", "flag_id", "session_id", "transfer_id", "stream_id",
                      "source_id", "source_revision", "candidate_id"):
            with self.subTest(field=field):
                changed = 2 if field == "source_revision" else "foreign" if field.endswith("source_id") or field == "candidate_id" else str(uuid4())
                self.assert_refused(lambda: self.record(replace(signal, identity=replace(signal.identity, **{field: changed}))))

    def test_concurrent_streams_cannot_cross_and_can_interleave(self):
        first, _ = self.bound()
        second, _ = self.bound(1)
        self.assertNotEqual(first.flag.transfer.stream.identity.stream_id, second.flag.transfer.stream.identity.stream_id)
        signal = self.signal(first)
        foreign = replace(signal, identity=replace(signal.identity, flag_id=second.flag.flag_id))
        self.assert_refused(lambda: self.record(foreign))
        self.record(signal)
        self.record(self.signal(second, received=3))
        self.record(self.signal(first, 2, received=5))
        self.assertEqual(self.row().flag.transfer.received_bytes, 5)
        self.assertEqual(self.row(1).flag.transfer.received_bytes, 3)
        self.assertEqual(self.row().flag.transfer.stream.last_sequence, 2)
        self.assertEqual(self.row(1).flag.transfer.stream.last_sequence, 1)

    def test_duplicate_latest_redelivery_is_read_only_after_reopen(self):
        row, _ = self.bound()
        signal = self.signal(row, received=2)
        changed = self.record(signal)
        before = self.journal.path.read_bytes()
        self.journal = DecisionJournal.reopen(self.journal.path, self.journal.store_id, **DEV)
        self.assertEqual(changed, self.record(signal))
        self.assertEqual(before, self.journal.path.read_bytes())
        self.assertEqual(changed.transfer.stream.last_signal, signal)
        self.assert_refused(lambda: self.record(replace(signal, received_bytes=3)))

    def test_sequence_gaps_stale_and_type_confusion_refused(self):
        row, _ = self.bound()
        initial = self.signal(row)
        for seq in (0, -1, 2, True, "1", 10001):
            with self.subTest(sequence=seq):
                self.assert_refused(lambda: self.record(replace(initial, sequence=seq)))
        self.record(initial)
        self.record(self.signal(row, 2, received=3))
        self.assert_refused(lambda: self.record(initial))
        self.assert_refused(lambda: self.record(self.signal(row, 4, received=5)))

    def test_signal_cannot_regress_change_total_or_finish_early(self):
        row, _ = self.bound()
        self.record(self.signal(row, received=5))
        valid = self.signal(row, 2, received=6)
        for changed in (replace(valid, received_bytes=4), replace(valid, total_bytes=len(self.payload)+1),
                        replace(valid, action="complete"), replace(valid, received_bytes=True),
                        replace(valid, total_bytes=None), replace(valid, action="cancel"),
                        replace(valid, action="unknown")):
            with self.subTest(changed=changed):
                self.assert_refused(lambda: self.record(changed))

    def test_legacy_direct_event_cannot_bypass_registered_stream_even_if_duplicate(self):
        row, _ = self.bound()
        self.record(self.signal(row, received=2))
        for action, counts in (("progress", dict(received_bytes=2, total_bytes=len(self.payload))),
                               ("cancel", {}), ("complete", dict(received_bytes=len(self.payload), total_bytes=len(self.payload)))):
            with self.subTest(action=action):
                self.assert_refused(lambda: self.journal.record_fixture_transfer(row.flag.flag_id,
                    row.flag.session_id, row.flag.transfer.transfer_id, action,
                    expected_revision=self.state().revision, **counts, **DEV))

    def test_stale_global_revision_requires_refresh_not_implicit_retry(self):
        row, _ = self.bound()
        signal = self.signal(row)
        rev = self.state().revision
        self.controller.open_saved_search(self.row(1), confirmed=True)
        self.assert_refused(lambda: self.record(signal, revision=rev))
        self.assertEqual(self.record(signal).transfer.received_bytes, 1)

    def test_close_then_restart_then_complete_requires_separate_verification(self):
        row, artifact = self.bound()
        self.record(self.signal(row, received=2))
        closed = self.controller.close_saved_search(self.row(), confirmed=True)
        self.assertFalse(closed.flag.session_open)
        self.journal = DecisionJournal.reopen(self.journal.path, self.journal.store_id, **DEV)
        self.controller = ManualDecisionReview(self.journal, **DEV)
        self.assertEqual(self.row().flag.transfer.stream.last_sequence, 1)
        complete = self.signal(row, 2, "complete", len(self.payload))
        done = self.record(complete)
        self.assertEqual(done.status, "verification_pending")
        self.assertIsNone(done.extraction_intent)
        self.assertFalse(done.session_open)
        with closing(PersistentStorageReservations.create(self.root, "stream-fixture", safety_floor_bytes=1, **DEV)) as store:
            with closing(PersistentJobJournal.create(store, **DEV)) as queue:
                self.assert_refused(lambda: self.journal.prepare_fixture_queue(done.flag_id, queue,
                    expected_revision=self.state().revision, confirmed=True, **DEV))
                self.assertFalse(queue.history())
                verified = self.journal.verify_fixture_completion(done.flag_id, done.session_id,
                    done.transfer.transfer_id, self.reviews[0], self.pending, self.source, artifact,
                    expected_sha256=sha256(self.payload).hexdigest(), expected_revision=self.state().revision,
                    writes_stopped=True, **ROUTE, **DEV)
                self.assertEqual(verified.extraction_intent, row.flag.transfer.planned_intent)
                prepared = self.journal.prepare_fixture_queue(done.flag_id, queue,
                    expected_revision=self.state().revision, confirmed=True, **DEV)
                queued = self.journal.reconcile_fixture_queue(prepared.flag_id, queue,
                    expected_revision=self.state().revision, confirmed=True, **DEV)
                self.assertEqual(queued.status, "extraction_queued")
                self.assertEqual(len(queue.history()), 1)
                self.assertEqual(self.record(complete), queued)
                self.assertEqual(len(queue.history()), 1)
                self.assertFalse(store.outstanding)
        self.assertEqual(self.path.read_bytes(), self.original_library)

    def test_terminal_then_retry_ignores_old_stream(self):
        for action in ("cancel", "fail"):
            index = 0 if action == "cancel" else 1
            row, _ = self.bound(index)
            terminal = self.signal(row, 1, action, None)
            stopped = self.record(terminal)
            self.assertIn(stopped.status, ("cancelled", "failed"))
            self.assertEqual(self.record(terminal), stopped)
            self.assert_refused(lambda: self.record(self.signal(row, 2)))
            self.controller.close_saved_search(self.row(index), confirmed=True)
            retry, _ = self.bound(index)
            self.assertNotEqual(retry.flag.transfer.stream.identity, terminal.identity)
            self.assert_refused(lambda: self.record(terminal))
            self.assertEqual(self.record(self.signal(retry)).status, "transferring")

    def test_persisted_forged_signal_refused_during_replay(self):
        row, _ = self.bound()
        signal = replace(self.signal(row), identity=replace(row.flag.transfer.stream.identity, stream_id=str(uuid4())))
        with closing(sqlite3.connect(self.journal.path)) as db, db:
            db.execute("INSERT INTO decision_events VALUES (?,?,?,?)", (self.state().revision+1,
                row.flag.flag_id, "stream_signal", module._json(asdict(signal))))
        with self.assertRaises(ValueError):
            DecisionJournal.reopen(self.journal.path, self.journal.store_id, **DEV)

    def test_replay_rejects_direct_event_bypass(self):
        row, _ = self.bound()
        with closing(sqlite3.connect(self.journal.path)) as db, db:
            db.execute("INSERT INTO decision_events VALUES (?,?,?,?)", (self.state().revision+1,
                row.flag.flag_id, "progress", module._json({"session_id": row.flag.session_id,
                    "transfer_id": row.flag.transfer.transfer_id, "received_bytes": 1,
                    "total_bytes": len(self.payload)})))
        with self.assertRaises(ValueError):
            self.state()

    def test_simultaneous_callbacks_conflict_safely_then_reconcile(self):
        first, _ = self.bound()
        second, _ = self.bound(1)
        revision = self.state().revision
        barrier = Barrier(2)
        signals = (self.signal(first, received=2), self.signal(second, received=3))

        def attempt(signal):
            barrier.wait(timeout=5)
            try:
                return self.record(signal, revision=revision)
            except ValueError as exc:
                return str(exc)

        with ThreadPoolExecutor(max_workers=2) as pool:
            outcomes = list(pool.map(attempt, signals))
        self.assertEqual(sum(isinstance(item, str) for item in outcomes), 1)
        self.assertEqual(self.state().revision, revision+1)
        for signal, item in zip(signals, outcomes):
            if isinstance(item, str):
                self.assertIn("history changed", item)
                self.record(signal)  # explicit fresh state after conflict
        self.assertEqual(self.state().revision, revision+2)
        self.assertEqual(self.row().flag.transfer.received_bytes, 2)
        self.assertEqual(self.row(1).flag.transfer.received_bytes, 3)

    def test_replay_rejects_reused_stream_correlation_across_transfers(self):
        first, _ = self.bound()
        second, _ = self.bound(1, register=False)
        forged = replace(first.flag.transfer.stream.identity, flag_id=second.flag.flag_id,
                         session_id=second.flag.session_id, transfer_id=second.flag.transfer.transfer_id,
                         candidate_id=second.flag.transfer.candidate_id)
        with closing(sqlite3.connect(self.journal.path)) as db, db:
            db.execute("INSERT INTO decision_events VALUES (?,?,?,?)", (self.state().revision+1,
                second.flag.flag_id, "attach_stream", module._json(asdict(forged))))
        with self.assertRaises(ValueError):
            DecisionJournal.reopen(self.journal.path, self.journal.store_id, **DEV)

    def test_replay_rejects_foreign_store_identity_even_with_matching_session(self):
        row, _ = self.bound(register=False)
        forged = module._stream_identity(row.flag, str(uuid4()), str(uuid4()))
        with closing(sqlite3.connect(self.journal.path)) as db, db:
            db.execute("INSERT INTO decision_events VALUES (?,?,?,?)", (self.state().revision+1,
                row.flag.flag_id, "attach_stream", module._json(asdict(forged))))
        with self.assertRaises(ValueError):
            self.state()

    def test_attach_after_progress_refused_and_source_library_unchanged(self):
        row, _ = self.bound(register=False)
        self.journal.record_fixture_transfer(row.flag.flag_id, row.flag.session_id,
            row.flag.transfer.transfer_id, "progress", received_bytes=1, total_bytes=len(self.payload),
            expected_revision=self.state().revision, **DEV)
        self.assert_refused(lambda: self.controller.attach_fixture_stream(self.row(), confirmed=True))
        self.assertEqual(self.path.read_bytes(), self.original_library)

    def test_atomic_stream_registration_with_binding(self):
        row = self.controller.open_saved_search(self.row(), confirmed=True)
        choice = self.controller.choose_candidate(row, "candidate-0-1")
        artifact = GeneratedSourceArtifact(self.source.source_id, self.source.revision,
                                           choice.candidate.candidate_id, self.payload)
        plan = self.controller.plan_choice(choice, self.pending, self.source, artifact, str(uuid4()), **ROUTE)
        bound = self.controller.bind_planned_choice(plan, self.pending, self.source, artifact,
            confirmed=True, register_stream=True, **ROUTE)
        self.assertEqual(bound, self.row())
        self.assertEqual(bound.revision, row.revision+2)
        self.assertIsNotNone(bound.flag.transfer.stream)
        self.assertEqual(bound.flag.transfer.stream.last_sequence, 0)
        self.assert_refused(lambda: self.journal.record_fixture_transfer(bound.flag.flag_id,
            bound.flag.session_id, bound.flag.transfer.transfer_id, "progress", received_bytes=1,
            total_bytes=len(self.payload), expected_revision=bound.revision, **DEV))
        self.assertEqual(self.record(self.signal(bound)).transfer.received_bytes, 1)

    def test_atomic_stream_registration_failure_rolls_back_binding(self):
        row = self.controller.open_saved_search(self.row(), confirmed=True)
        choice = self.controller.choose_candidate(row, "candidate-0-1")
        artifact = GeneratedSourceArtifact(self.source.source_id, self.source.revision,
                                           choice.candidate.candidate_id, self.payload)
        plan = self.controller.plan_choice(choice, self.pending, self.source, artifact, str(uuid4()), **ROUTE)
        real = DecisionJournal._append

        def interrupt(journal, db, state, flag_id, action, payload):
            if action == "attach_stream":
                raise OSError("synthetic interruption before stream registration")
            return real(journal, db, state, flag_id, action, payload)

        with patch.object(DecisionJournal, "_append", interrupt):
            self.assert_refused(lambda: self.controller.bind_planned_choice(plan, self.pending,
                self.source, artifact, confirmed=True, register_stream=True, **ROUTE), OSError)
        self.assertIsNone(self.row().flag.transfer)
        self.assertEqual(self.row().flag.status, "review_open")
        self.assert_refused(lambda: self.controller.bind_planned_choice(plan, self.pending,
            self.source, artifact, confirmed=True, register_stream=1, **ROUTE))
        bound = self.controller.bind_planned_choice(plan, self.pending, self.source, artifact,
            confirmed=True, register_stream=True, **ROUTE)
        self.assertIsNotNone(bound.flag.transfer.stream)
        self.assertEqual(self.path.read_bytes(), self.original_library)
