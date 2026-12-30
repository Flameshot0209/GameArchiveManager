"""Generated request ownership and callback boundary, no browser or network."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from pathlib import Path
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
from game_archive_manager.library.drive_identity import VolumeObservation, VolumeSnapshot, reconcile_volumes
from game_archive_manager.library.fixture_acquisition_plan import GeneratedSourceArtifact
from game_archive_manager.library.fixture_browser_bridge import FixtureBrowserBridge, FixtureBrowserCallback
from game_archive_manager.library.manual_decision_review import ManualDecisionReview
from game_archive_manager.library.pending_download_review import read_pending_snapshot
from game_archive_manager.library.persistent_storage_reservations import PersistentStorageReservations
from game_archive_manager.library.source_adapter import FixtureSourceCatalog, review_fixture_source
from game_archive_manager.library.source_selection import SourceCandidate, SourcePolicy, SourceRequest
from game_archive_manager.library.storage_reservation import CapacityEvidence, CapacityReading, CapacityScope

STAGE = "01234567-89ab-4cde-8012-3456789abcde"
DEST = "11234567-89ab-4cde-8012-3456789abcde"
ROUTE = dict(staging_volume_id=STAGE, destination_volume_id=DEST)
DEV = dict(development_mode=True)
CONFIRM = dict(confirmed=True)


class FixtureBrowserBridgeTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="gam-browser-bridge-tests-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.library_path = self.root / "generated-library.sqlite3"
        lib = LibraryDatabase(self.library_path)
        lib.initialize()
        titles = ("Generated Flight", "Generated Racing")
        versions = tuple(lib.list_versions(lib.create_game(title, "PS2"))[0]["id"] for title in titles)
        DigitalArchive(self.library_path).initialize()
        self.library_bytes = self.library_path.read_bytes()
        self.pending = read_pending_snapshot(self.library_path, platform="PS2", **DEV)
        self.policy = SourcePolicy("fixture-browser", "PS2", ("English",), ("USA",), (".zip",), ((".iso",),))
        candidates = tuple(SourceCandidate(f"candidate-{i}-{j}", self.policy.source_id, "PS2",
            title, "", "", "", ("English",), "USA", ".zip", (".iso",))
            for i, title in enumerate(titles) for j in range(2))
        self.source = FixtureSourceCatalog(self.policy.source_id, 1, candidates)
        with patch.object(module, "mkdtemp", lambda *, prefix: mkdtemp(prefix=prefix, dir=self.root)):
            self.journal = DecisionJournal.create(**DEV)
        self.controller = ManualDecisionReview(self.journal, **DEV)
        self.bridge = FixtureBrowserBridge(self.journal, **DEV)
        self.flags = []
        for version in versions:
            reviewed = review_fixture_source(self.pending, SourceRequest(version), self.policy, self.source, **DEV)
            flag = self.journal.flag(reviewed, self.pending, self.source,
                                     expected_revision=self.state().revision, **DEV)
            self.flags.append(flag.flag_id)
        self.store = PersistentStorageReservations.create(self.root, "generated-bridge", safety_floor_bytes=1, **DEV)
        self.addCleanup(self.store.close)
        self.volumes = reconcile_volumes((), VolumeSnapshot((VolumeObservation(STAGE, ("D:\\",)),
            VolumeObservation(DEST, ("E:\\",))), True))
        self.evidence = (CapacityEvidence(CapacityScope(STAGE, "D:\\"), CapacityReading(10000, 10000), None),
                         CapacityEvidence(CapacityScope(DEST, "E:\\"), CapacityReading(10000, 10000), None))
        output = BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("fixture.iso", b"synthetic generated content")
        self.payload = output.getvalue()

    def state(self):
        return self.journal.snapshot(**DEV)

    def row(self, index=0):
        return next(r for r in self.controller.capture().rows if r.flag.flag_id == self.flags[index])

    def plan(self, index=0, page=None):
        if page is None:
            row = self.controller.open_saved_search(self.row(index), **CONFIRM)
            page = self.bridge.open_page(row, **CONFIRM)
        row = self.row(index)
        choice = self.controller.choose_candidate(row, f"candidate-{index}-1")
        artifact = GeneratedSourceArtifact(self.source.source_id, self.source.revision,
                                           choice.candidate.candidate_id, self.payload)
        planned = self.controller.plan_choice(choice, self.pending, self.source, artifact, str(uuid4()), **ROUTE)
        return page, planned, artifact

    def args(self, artifact, **changes):
        values = dict(pending=self.pending, catalog=self.source, artifact=artifact,
                      reservations=self.store, volumes=self.volumes, evidence=self.evidence)
        values.update(changes)
        return values

    def prepare(self, index=0):
        page, planned, artifact = self.plan(index)
        request = self.bridge.prepare_request(page, planned, **self.args(artifact), **CONFIRM)
        return page, request, artifact

    def start(self, index=0):
        page, request, artifact = self.prepare(index)
        view = self.bridge.start_request(page, request, **self.args(artifact), **CONFIRM)
        return page, request, view

    def refused(self, fn, exception=ValueError):
        before = (self.journal.path.read_bytes(), self.store.store.path.read_bytes(), self.state())
        with self.assertRaises(exception):
            fn()
        after = (self.journal.path.read_bytes(), self.store.store.path.read_bytes(), self.state())
        self.assertEqual(before, after)

    def test_explicit_development_confirmation_and_read_only_preparation(self):
        with self.assertRaises(PermissionError):
            FixtureBrowserBridge(self.journal)
        row = self.controller.open_saved_search(self.row(), **CONFIRM)
        self.refused(lambda: self.bridge.open_page(row), PermissionError)
        self.refused(lambda: self.bridge.open_page(replace(row, revision=0), **CONFIRM))
        page = self.bridge.open_page(row, **CONFIRM)
        self.refused(lambda: self.bridge.open_page(row, **CONFIRM))
        _, planned, artifact = self.plan(page=page)
        self.refused(lambda: self.bridge.prepare_request(page, planned, **self.args(artifact)), PermissionError)
        before = (self.journal.path.read_bytes(), self.store.store.path.read_bytes())
        request = self.bridge.prepare_request(page, planned, **self.args(artifact), **CONFIRM)
        self.assertEqual(before, (self.journal.path.read_bytes(), self.store.store.path.read_bytes()))
        self.assertEqual(self.bridge.inspect(page, request).phase, "prepared")
        self.assertIsNone(self.row().flag.transfer)
        self.refused(lambda: self.bridge.start_request(page, request, **self.args(artifact)), PermissionError)
        self.refused(lambda: self.bridge.deliver(page, request, FixtureBrowserCallback(1, "progress", 1)))
        self.refused(lambda: self.bridge.prepare_request(page, planned, **self.args(artifact), **CONFIRM))

    def test_distinct_pages_and_exact_request_object_ownership(self):
        a, ar, _ = self.start()
        b, br, _ = self.start(1)
        self.assertNotEqual(a.profile_id, b.profile_id)
        self.assertNotEqual(a.page_id, b.page_id)
        self.assertNotEqual(ar.request_id, br.request_id)
        cb = FixtureBrowserCallback(1, "progress", 1)
        self.refused(lambda: self.bridge.deliver(a, br, cb))
        self.refused(lambda: self.bridge.deliver(replace(a), ar, cb))
        self.refused(lambda: self.bridge.deliver(a, replace(ar), cb))
        self.refused(lambda: FixtureBrowserBridge(self.journal, **DEV).deliver(a, ar, cb))
        self.bridge.deliver(a, ar, cb)
        self.bridge.deliver(b, br, FixtureBrowserCallback(1, "progress", 3))
        self.assertEqual(self.row().flag.transfer.received_bytes, 1)
        self.assertEqual(self.row(1).flag.transfer.received_bytes, 3)

    def test_capacity_unknown_and_insufficient_do_not_prepare(self):
        page, planned, artifact = self.plan()
        variants = ((), (replace(self.evidence[0], reading=CapacityReading(1, 1)), self.evidence[1]),
                    (replace(self.evidence[0], reading=None, reason="fixture_unknown"), self.evidence[1]))
        for evidence in variants:
            with self.subTest(evidence=evidence):
                self.refused(lambda: self.bridge.prepare_request(page, planned,
                    **self.args(artifact, evidence=evidence), **CONFIRM))
        self.assertIsNotNone(self.bridge.prepare_request(page, planned, **self.args(artifact), **CONFIRM))

    def test_capacity_changed_even_if_still_fits_requires_reprepare(self):
        page, request, artifact = self.prepare()
        changed = (replace(self.evidence[0], reading=CapacityReading(9999, 9999)), self.evidence[1])
        self.refused(lambda: self.bridge.start_request(page, request, **self.args(artifact, evidence=changed), **CONFIRM))
        self.bridge.discard_prepared(page, request, **CONFIRM)
        _, planned, artifact = self.plan(page=page)
        replacement = self.bridge.prepare_request(page, planned, **self.args(artifact, evidence=changed), **CONFIRM)
        self.refused(lambda: self.bridge.start_request(page, request, **self.args(artifact), **CONFIRM))
        self.assertEqual(self.bridge.start_request(page, replacement, **self.args(artifact, evidence=changed), **CONFIRM).phase, "started")
        self.assertFalse(self.store.outstanding)

    def test_source_and_revision_changes_require_new_review(self):
        page, request, artifact = self.prepare()
        self.refused(lambda: self.bridge.start_request(page, request,
            **self.args(artifact, catalog=replace(self.source, revision=2)), **CONFIRM))
        self.controller.open_saved_search(self.row(1), **CONFIRM)
        self.assertTrue(self.bridge.inspect(page, request).reconciliation_required)
        self.refused(lambda: self.bridge.start_request(page, request, **self.args(artifact), **CONFIRM))
        self.bridge.discard_prepared(page, request, **CONFIRM)
        self.assertIsNone(self.row().flag.transfer)

    def test_visible_revalidation_allows_only_unrelated_progress_and_preserves_exact_request(self):
        first, first_request, _ = self.start()
        page, request, artifact = self.prepare(1)
        self.bridge.deliver(first, first_request, FixtureBrowserCallback(1, "progress", 1))
        self.assertTrue(self.bridge.inspect(page, request).reconciliation_required)
        self.refused(lambda: self.bridge.start_request(page, request, **self.args(artifact), **CONFIRM))
        self.refused(lambda: self.bridge.revalidate_prepared_progress(page, request, **self.args(artifact)),
                     PermissionError)
        before = (self.journal.path.read_bytes(), self.store.store.path.read_bytes(), self.state())
        view = self.bridge.revalidate_prepared_progress(page, request, **self.args(artifact), **CONFIRM)
        self.assertIs(view.request, request)
        self.assertEqual(view.phase, "prepared")
        self.assertFalse(view.reconciliation_required)
        self.assertEqual(before, (self.journal.path.read_bytes(), self.store.store.path.read_bytes(), self.state()))
        self.bridge.deliver(first, first_request, FixtureBrowserCallback(2, "progress", 2))
        self.assertTrue(self.bridge.inspect(page, request).reconciliation_required)
        self.bridge.revalidate_prepared_progress(page, request, **self.args(artifact), **CONFIRM)
        self.assertEqual(self.bridge.start_request(page, request, **self.args(artifact), **CONFIRM).phase, "started")
        self.assertEqual(self.row().flag.transfer.received_bytes, 2)

    def test_visible_revalidation_refuses_decisions_and_changed_evidence(self):
        first, first_request, _ = self.start()
        page, request, artifact = self.prepare(1)
        self.bridge.deliver(first, first_request, FixtureBrowserCallback(1, "progress", 1))
        changed = (replace(self.evidence[0], reading=CapacityReading(9999, 9999)), self.evidence[1])
        for inputs in (self.args(artifact, evidence=changed),
                       self.args(artifact, catalog=replace(self.source, revision=2)),
                       self.args(replace(artifact, payload=artifact.payload + b"x"))):
            with self.subTest(inputs=inputs):
                self.refused(lambda: self.bridge.revalidate_prepared_progress(page, request, **inputs, **CONFIRM))
                self.assertTrue(self.bridge.inspect(page, request).reconciliation_required)
        self.bridge.deliver(first, first_request, FixtureBrowserCallback(2, "cancel"))
        self.refused(lambda: self.bridge.revalidate_prepared_progress(page, request, **self.args(artifact), **CONFIRM))
        self.assertTrue(self.bridge.inspect(page, request).reconciliation_required)
        self.assertIsNone(self.row(1).flag.transfer)

    def test_visible_revalidation_refuses_unrelated_open_even_with_same_candidate(self):
        page, request, artifact = self.prepare()
        self.controller.open_saved_search(self.row(1), **CONFIRM)
        self.refused(lambda: self.bridge.revalidate_prepared_progress(page, request, **self.args(artifact), **CONFIRM))
        self.assertTrue(self.bridge.inspect(page, request).reconciliation_required)
        self.assertIsNone(self.row().flag.transfer)

    def test_start_registers_exact_stream_atomically_without_reservation(self):
        page, request, artifact = self.prepare()
        before = self.state().revision
        started = self.bridge.start_request(page, request, **self.args(artifact), **CONFIRM)
        self.assertEqual(started.journal_revision, before+2)
        self.assertEqual(started.journal_status, "transferring")
        self.assertEqual(started.recorded_bytes, 0)
        self.assertIsNone(started.reported_percent)
        self.assertIsNotNone(self.row().flag.transfer.stream)
        self.assertFalse(self.store.outstanding)
        self.refused(lambda: self.bridge.start_request(page, request, **self.args(artifact), **CONFIRM))
        self.refused(lambda: self.bridge.discard_prepared(page, request, **CONFIRM))

    def test_unknown_reported_total_indeterminate_and_known_total_updates(self):
        page, request, _ = self.start()
        unknown = self.bridge.deliver(page, request, FixtureBrowserCallback(1, "progress", 5))
        self.assertEqual(unknown.recorded_bytes, 5)
        self.assertIsNone(unknown.reported_total_bytes)
        self.assertIsNone(unknown.reported_percent)
        self.assertIn("planned bytes", self.row().historical_progress)
        self.assertEqual(self.row().flag.transfer.total_bytes, len(self.payload))
        known = self.bridge.deliver(page, request, FixtureBrowserCallback(2, "progress", 8, len(self.payload)))
        self.assertEqual(known.reported_total_bytes, len(self.payload))
        self.assertAlmostEqual(known.reported_percent, 800 / len(self.payload))
        self.refused(lambda: self.bridge.deliver(page, request, FixtureBrowserCallback(3, "progress", 9)))

    def test_wrong_total_regression_gap_boolean_and_conflicting_duplicate_refused(self):
        page, request, _ = self.start()
        self.bridge.deliver(page, request, FixtureBrowserCallback(1, "progress", 5))
        for cb in (FixtureBrowserCallback(2, "progress", 4), FixtureBrowserCallback(3, "progress", 6),
                   FixtureBrowserCallback(2, "progress", 6, len(self.payload)+1),
                   FixtureBrowserCallback(2, "progress", True), FixtureBrowserCallback(True, "progress", 5),
                   FixtureBrowserCallback(1, "progress", 5, len(self.payload)),
                   FixtureBrowserCallback(2, "complete", 6), FixtureBrowserCallback(2, "cancel", 5)):
            with self.subTest(cb=cb):
                self.refused(lambda: self.bridge.deliver(page, request, cb))

    def test_exact_duplicate_is_read_only_and_no_automatic_queue_on_completion(self):
        page, request, _ = self.start()
        cb = FixtureBrowserCallback(1, "complete", len(self.payload))
        done = self.bridge.deliver(page, request, cb)
        before = self.journal.path.read_bytes()
        self.assertEqual(self.bridge.deliver(page, request, cb), done)
        self.assertEqual(before, self.journal.path.read_bytes())
        self.assertEqual(done.phase, "terminal")
        self.assertEqual(done.journal_status, "verification_pending")
        self.assertIsNone(done.reported_percent)
        self.assertIsNone(self.row().flag.extraction_intent)
        self.assertIsNone(self.row().flag.queue_binding)
        self.refused(lambda: self.bridge.deliver(page, request, FixtureBrowserCallback(2, "progress", len(self.payload))))

    def test_close_before_start_defers_and_revokes_old_request(self):
        page, request, artifact = self.prepare()
        result = self.bridge.close_page(page, **CONFIRM)
        self.assertEqual(result.flag.status, "deferred")
        self.assertIsNone(result.flag.transfer)
        self.refused(lambda: self.bridge.deliver(page, request, FixtureBrowserCallback(1, "progress", 1)))
        self.refused(lambda: self.bridge.start_request(page, request, **self.args(artifact), **CONFIRM))
        new_page, new_request, _ = self.prepare()
        self.assertNotEqual(new_page.session_id, page.session_id)
        self.refused(lambda: self.bridge.deliver(new_page, request, FixtureBrowserCallback(1, "progress", 1)))
        self.assertNotEqual(new_request.request_id, request.request_id)

    def test_close_after_start_retains_progress_then_accepts_completion(self):
        page, request, _ = self.start()
        self.bridge.deliver(page, request, FixtureBrowserCallback(1, "progress", 4))
        closed = self.bridge.close_page(page, **CONFIRM)
        self.assertFalse(closed.flag.session_open)
        self.assertEqual(closed.flag.status, "transferring")
        self.assertEqual(closed.flag.transfer.received_bytes, 4)
        done = self.bridge.deliver(page, request, FixtureBrowserCallback(2, "complete", len(self.payload), len(self.payload)))
        self.assertFalse(done.session_open)
        self.assertEqual(done.journal_status, "verification_pending")
        self.assertEqual(done.reported_percent, 100)
        self.assertEqual(self.library_path.read_bytes(), self.library_bytes)

    def test_failure_and_cancellation_are_terminal_and_do_not_queue(self):
        for i, action in enumerate(("cancel", "fail")):
            page, request, _ = self.start(i)
            self.bridge.deliver(page, request, FixtureBrowserCallback(1, "progress", 5))
            cb = FixtureBrowserCallback(2, action)
            stopped = self.bridge.deliver(page, request, cb)
            self.assertEqual(stopped.recorded_bytes, 5)
            self.assertEqual(stopped.phase, "terminal")
            self.assertIn(stopped.journal_status, ("cancelled", "failed"))
            self.assertEqual(self.bridge.deliver(page, request, cb), stopped)
            self.assertIsNone(self.row(i).flag.extraction_intent)
            self.refused(lambda: self.bridge.deliver(page, request, FixtureBrowserCallback(3, "progress", 6)))

    def test_lost_callback_response_retries_raw_event_exactly(self):
        page, request, _ = self.start()
        cb = FixtureBrowserCallback(1, "progress", 5)
        real = DecisionJournal.record_fixture_stream_signal
        def lose_response(journal, *args, **kwargs):
            real(journal, *args, **kwargs)
            raise OSError("fixture response lost after commit")
        with patch.object(DecisionJournal, "record_fixture_stream_signal", lose_response):
            with self.assertRaises(OSError):
                self.bridge.deliver(page, request, cb)
        self.assertTrue(self.bridge.inspect(page, request).reconciliation_required)
        self.refused(lambda: self.bridge.deliver(page, request, replace(cb, reported_total_bytes=len(self.payload))))
        before = self.journal.path.read_bytes()
        recovered = self.bridge.deliver(page, request, cb)
        self.assertEqual(before, self.journal.path.read_bytes())
        self.assertFalse(recovered.reconciliation_required)
        self.assertIsNone(recovered.reported_total_bytes)
        self.assertEqual(recovered.last_sequence, 1)

    def test_uncertain_start_commit_does_not_adopt_or_retry_persisted_stream(self):
        page, request, artifact = self.prepare()
        real = ManualDecisionReview.bind_planned_choice
        def lose_response(controller, *args, **kwargs):
            real(controller, *args, **kwargs)
            raise OSError("fixture start response lost after commit")
        with patch.object(ManualDecisionReview, "bind_planned_choice", lose_response):
            with self.assertRaises(OSError):
                self.bridge.start_request(page, request, **self.args(artifact), **CONFIRM)
        view = self.bridge.inspect(page, request)
        self.assertTrue(view.reconciliation_required)
        self.assertEqual(view.phase, "start_uncertain")
        self.assertIsNotNone(self.row().flag.transfer.stream)
        self.refused(lambda: self.bridge.start_request(page, request, **self.args(artifact), **CONFIRM))
        self.refused(lambda: self.bridge.deliver(page, request, FixtureBrowserCallback(1, "progress", 1)))
        self.refused(lambda: self.bridge.discard_prepared(page, request, **CONFIRM))
        self.assertEqual(self.bridge.close_page(page, **CONFIRM).flag.status, "transferring")

    def test_uncertain_start_without_commit_can_explicitly_discard(self):
        page, request, artifact = self.prepare()
        with patch.object(ManualDecisionReview, "bind_planned_choice", side_effect=OSError("pre-commit fixture failure")):
            self.refused(lambda: self.bridge.start_request(page, request, **self.args(artifact), **CONFIRM), OSError)
        self.assertTrue(self.bridge.inspect(page, request).reconciliation_required)
        self.assertIsNone(self.row().flag.transfer)
        self.bridge.discard_prepared(page, request, **CONFIRM)
        _, plan, artifact = self.plan(page=page)
        self.assertIsNotNone(self.bridge.prepare_request(page, plan, **self.args(artifact), **CONFIRM))

    def test_external_stream_advance_does_not_adopt_or_overwrite(self):
        page, request, _ = self.start()
        row = self.row()
        identity = row.flag.transfer.stream.identity
        self.journal.record_fixture_stream_signal(FixtureTransferSignal(identity, 1, "progress", 5, len(self.payload)),
                                                  expected_revision=row.revision, **DEV)
        self.assertTrue(self.bridge.inspect(page, request).reconciliation_required)
        self.refused(lambda: self.bridge.deliver(page, request, FixtureBrowserCallback(1, "progress", 5)))

    def test_restart_does_not_adopt_persisted_request_or_profile(self):
        page, request, _ = self.start()
        self.bridge.deliver(page, request, FixtureBrowserCallback(1, "progress", 5))
        reopened = DecisionJournal.reopen(self.journal.path, self.journal.store_id, **DEV)
        fresh = FixtureBrowserBridge(reopened, **DEV)
        self.refused(lambda: fresh.deliver(page, request, FixtureBrowserCallback(2, "progress", 6)))
        self.refused(lambda: fresh.open_page(self.row(), **CONFIRM))
        self.assertEqual(reopened.snapshot(**DEV), self.state())
        self.assertEqual(self.row().flag.transfer.received_bytes, 5)

    def test_two_bridges_compete_for_same_review_only_one_can_bind(self):
        page, planned, artifact = self.plan()
        left = self.bridge.prepare_request(page, planned, **self.args(artifact), **CONFIRM)
        other = FixtureBrowserBridge(self.journal, **DEV)
        right_page = other.open_page(self.row(), **CONFIRM)
        right = other.prepare_request(right_page, planned, **self.args(artifact), **CONFIRM)
        self.bridge.start_request(page, left, **self.args(artifact), **CONFIRM)
        self.refused(lambda: other.start_request(right_page, right, **self.args(artifact), **CONFIRM))
        self.assertTrue(other.inspect(right_page, right).reconciliation_required)
        self.assertEqual(other.inspect(right_page, right).recorded_bytes, 0)
        self.refused(lambda: other.deliver(right_page, right, FixtureBrowserCallback(1, "progress", 2)))
        self.bridge.deliver(page, left, FixtureBrowserCallback(1, "progress", 2))
        self.assertEqual(self.row().flag.transfer.received_bytes, 2)
        self.assertEqual(other.inspect(right_page, right).recorded_bytes, 0)

    def test_changed_reservation_store_identity_refuses_start(self):
        page, request, artifact = self.prepare()
        other = PersistentStorageReservations.create(self.root, "other-fixture-store", safety_floor_bytes=1, **DEV)
        try:
            self.refused(lambda: self.bridge.start_request(page, request,
                **self.args(artifact, reservations=other), **CONFIRM))
            self.assertFalse(other.outstanding)
        finally:
            other.close()

    def test_revision_conflict_before_callback_commit_requires_exact_retry(self):
        page, request, _ = self.start()
        callback = FixtureBrowserCallback(1, "progress", 3)
        real = DecisionJournal.record_fixture_stream_signal
        def conflict(journal, signal, **kwargs):
            self.controller.open_saved_search(self.row(1), **CONFIRM)
            return real(journal, signal, **kwargs)
        with patch.object(DecisionJournal, "record_fixture_stream_signal", conflict):
            with self.assertRaises(ValueError):
                self.bridge.deliver(page, request, callback)
        self.assertEqual(self.row().flag.transfer.received_bytes, 0)
        self.assertTrue(self.bridge.inspect(page, request).reconciliation_required)
        self.refused(lambda: self.bridge.deliver(page, request, replace(callback, received_bytes=4)))
        view = self.bridge.deliver(page, request, callback)
        self.assertEqual(view.recorded_bytes, 3)
        self.assertFalse(view.reconciliation_required)

    def test_two_threads_deliver_distinct_registered_requests(self):
        a, ar, _ = self.start()
        b, br, _ = self.start(1)
        barrier = Barrier(2)
        def deliver(item):
            page, request, received = item
            barrier.wait(timeout=5)
            return self.bridge.deliver(page, request, FixtureBrowserCallback(1, "progress", received))
        with ThreadPoolExecutor(max_workers=2) as pool:
            left, right = pool.map(deliver, ((a, ar, 4), (b, br, 7)))
        self.assertEqual((left.recorded_bytes, right.recorded_bytes), (4, 7))
        self.assertEqual(self.row().flag.transfer.received_bytes, 4)
        self.assertEqual(self.row(1).flag.transfer.received_bytes, 7)
        self.assertFalse(self.store.outstanding)
