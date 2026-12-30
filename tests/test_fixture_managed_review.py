"""End-to-end generated manual review presentation; no browser or real archive."""
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp
import unittest
from unittest.mock import patch
from uuid import uuid4
import zipfile

from game_archive_manager.library import decision_journal as module
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.decision_journal import DecisionJournal
from game_archive_manager.library.drive_identity import VolumeObservation, VolumeSnapshot, reconcile_volumes
from game_archive_manager.library.fixture_acquisition_plan import GeneratedSourceArtifact
from game_archive_manager.library.fixture_browser_bridge import FixtureBrowserCallback
from game_archive_manager.library.fixture_managed_review import FixtureManagedReview
from game_archive_manager.library.manual_decision_review import ManualDecisionReview
from game_archive_manager.library.pending_download_review import read_pending_snapshot
from game_archive_manager.library.persistent_storage_reservations import PersistentStorageReservations
from game_archive_manager.library.source_adapter import FixtureSourceCatalog, review_fixture_source
from game_archive_manager.library.source_selection import SourceCandidate, SourcePolicy, SourceRequest
from game_archive_manager.library.storage_reservation import CapacityEvidence, CapacityReading, CapacityScope

DEV = dict(development_mode=True)
CONFIRM = dict(confirmed=True)
STAGE = "01234567-89ab-4cde-8012-3456789abcde"
DEST = "11234567-89ab-4cde-8012-3456789abcde"


class FixtureManagedReviewTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory(prefix="gam-managed-review-tests-")
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.path = root / "generated-library.sqlite3"
        library = LibraryDatabase(self.path)
        library.initialize()
        titles = ("Generated Adventure", "Generated Racing", "Generated Puzzle")
        versions = tuple(library.list_versions(library.create_game(title, "PS2"))[0]["id"] for title in titles)
        DigitalArchive(self.path).initialize()
        self.original = self.path.read_bytes()
        self.pending = read_pending_snapshot(self.path, platform="PS2", **DEV)
        policy = SourcePolicy("generated-managed-review", "PS2", ("English",), ("USA",),
                              (".zip",), ((".iso",),))
        self.catalog = FixtureSourceCatalog(policy.source_id, 1, tuple(
            SourceCandidate(f"candidate-{i}-{j}", policy.source_id, "PS2", title, "", "", "",
                            ("English",), "USA", ".zip", (".iso",))
            for i, title in enumerate(titles) for j in range(2)))
        with patch.object(module, "mkdtemp", lambda *, prefix: mkdtemp(prefix=prefix, dir=root)):
            self.journal = DecisionJournal.create(**DEV)
        self.review = FixtureManagedReview(self.journal, **DEV)
        for version in versions[:2]:
            reviewed = review_fixture_source(self.pending, SourceRequest(version), policy, self.catalog, **DEV)
            self.journal.flag(reviewed, self.pending, self.catalog,
                              expected_revision=self.journal.snapshot(**DEV).revision, **DEV)
        self.store = PersistentStorageReservations.create(root, "generated-managed-review", safety_floor_bytes=1, **DEV)
        self.addCleanup(self.store.close)
        self.reservation_bytes = self.store.store.path.read_bytes()
        self.volumes = reconcile_volumes((), VolumeSnapshot((VolumeObservation(STAGE, ("D:\\",)),
            VolumeObservation(DEST, ("E:\\",))), True))
        self.evidence = (CapacityEvidence(CapacityScope(STAGE, "D:\\"), CapacityReading(10000, 10000), None),
                         CapacityEvidence(CapacityScope(DEST, "E:\\"), CapacityReading(10000, 10000), None))
        archive = BytesIO()
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("fixture.iso", b"generated fixture data")
        self.payload = archive.getvalue()

    def tearDown(self):
        self.assertEqual(self.original, self.path.read_bytes())
        self.assertEqual(self.reservation_bytes, self.store.store.path.read_bytes())

    def row(self, index=0, *, review=None):
        return (self.review if review is None else review).capture().rows[index]

    def prepare(self, index=0, *, page=None):
        if page is None:
            page = self.review.open_review(self.row(index).row, **CONFIRM)
        choice = self.review.choose_candidate(self.row(index).row, f"candidate-{index}-1")
        artifact = GeneratedSourceArtifact(self.catalog.source_id, self.catalog.revision,
                                           choice.candidate.candidate_id, self.payload)
        plan = self.review.plan_choice(choice, self.pending, self.catalog, artifact, str(uuid4()),
                                       staging_volume_id=STAGE, destination_volume_id=DEST)
        inputs = dict(pending=self.pending, catalog=self.catalog, artifact=artifact,
                      reservations=self.store, volumes=self.volumes, evidence=self.evidence)
        request = self.review.prepare_request(page, plan, **inputs, **CONFIRM)
        return page, request, inputs

    def start(self, index=0):
        page, request, inputs = self.prepare(index)
        self.review.start_request(page, request, **inputs, **CONFIRM)
        return page, request

    def test_synthetic_only_and_capture_is_read_only(self):
        with self.assertRaises(PermissionError):
            FixtureManagedReview(self.journal)
        before = self.journal.path.read_bytes()
        snapshot = self.review.capture()
        self.assertEqual(len(snapshot.rows), 2)
        self.assertTrue(all(r.kind == "saved_review" and r.live_percent is None for r in snapshot.rows))
        self.assertEqual(before, self.journal.path.read_bytes())
        with self.assertRaises(PermissionError):
            self.review.open_review(snapshot.rows[0].row)
        self.assertEqual(before, self.journal.path.read_bytes())

    def test_prepare_discard_and_close_before_start_are_unbound(self):
        page = self.review.open_review(self.row().row, **CONFIRM)
        self.assertTrue(self.row().can_prepare)
        before = self.journal.path.read_bytes()
        _, request, _ = self.prepare(page=page)
        prepared = self.row()
        self.assertEqual(prepared.kind, "prepared")
        self.assertTrue(prepared.can_start)
        self.assertIsNone(prepared.live_percent)
        self.assertEqual(before, self.journal.path.read_bytes())
        self.review.discard_prepared(page, request, **CONFIRM)
        self.assertTrue(self.row().can_prepare)
        _, second, _ = self.prepare(page=page)
        self.review.close_page(page, **CONFIRM)
        deferred = self.row()
        self.assertEqual(deferred.row.flag.status, "deferred")
        self.assertIsNone(deferred.callback)
        self.assertFalse(deferred.can_start)
        self.assertFalse(deferred.can_prepare)
        self.assertFalse(deferred.can_close)
        with self.assertRaises(ValueError):
            self.review.deliver(page, second, FixtureBrowserCallback(1, "progress", 1))

    def test_closed_review_retains_live_progress_and_other_review_continues(self):
        a, ar = self.start()
        self.review.deliver(a, ar, FixtureBrowserCallback(1, "progress", 10))
        self.assertEqual(self.row().kind, "started")
        self.assertIsNone(self.row().live_percent)
        self.assertIn("total unknown", self.row().progress_text)
        self.review.close_page(a, **CONFIRM)
        b, br = self.start(1)
        self.review.deliver(b, br, FixtureBrowserCallback(1, "progress", 20, br.expected_bytes))
        self.review.deliver(a, ar, FixtureBrowserCallback(2, "progress", 30, ar.expected_bytes))
        first, second = self.review.capture().rows
        self.assertFalse(first.row.flag.session_open)
        self.assertTrue(second.row.flag.session_open)
        self.assertEqual(first.live_percent, 3000 / ar.expected_bytes)
        self.assertEqual(second.live_percent, 2000 / br.expected_bytes)
        self.assertFalse(first.can_close)
        self.assertTrue(second.can_close)
        self.review.deliver(a, ar, FixtureBrowserCallback(3, "complete", ar.expected_bytes, ar.expected_bytes))
        self.assertEqual(self.row().kind, "terminal")
        self.assertEqual(self.row().live_percent, 100)
        self.assertEqual(self.row().row.flag.status, "verification_pending")
        self.assertIsNone(self.row().row.flag.extraction_intent)
        self.assertEqual(self.row(1).kind, "started")

    def test_foreign_and_copied_handles_do_not_affect_other_rows(self):
        a, ar = self.start()
        b, br = self.start(1)
        before = self.journal.path.read_bytes()
        for page, request in ((a, br), (replace(a), ar), (a, replace(ar))):
            with self.assertRaises(ValueError):
                self.review.deliver(page, request, FixtureBrowserCallback(1, "progress", 1))
        self.assertEqual(before, self.journal.path.read_bytes())
        self.assertEqual(self.row().callback.recorded_bytes, 0)
        self.assertEqual(self.row(1).callback.recorded_bytes, 0)

    def test_restart_does_not_adopt_active_or_terminal_request(self):
        page, request = self.start()
        self.review.deliver(page, request, FixtureBrowserCallback(1, "progress", 12, request.expected_bytes))
        restarted = FixtureManagedReview(self.journal, **DEV)
        historical = self.row(review=restarted)
        self.assertEqual(historical.kind, "reconciliation_required")
        self.assertIsNone(historical.callback)
        self.assertIsNone(historical.live_percent)
        self.assertFalse(historical.can_start)
        with self.assertRaises(ValueError):
            restarted.attach_open_review(historical.row, **CONFIRM)
        with self.assertRaises(ValueError):
            restarted.deliver(page, request, FixtureBrowserCallback(2, "progress", 13))
        self.review.deliver(page, request, FixtureBrowserCallback(2, "complete", request.expected_bytes,
                                                                  request.expected_bytes))
        completed = self.row(review=restarted)
        self.assertEqual(completed.kind, "historical")
        self.assertIn("Historical", completed.progress_text)
        self.assertIsNone(completed.live_percent)

    def test_uncertain_start_receipt_has_no_attributed_bytes_and_cannot_retry(self):
        page, request, inputs = self.prepare()
        original = ManualDecisionReview.bind_planned_choice

        def lose_response(controller, *args, **kwargs):
            original(controller, *args, **kwargs)
            raise OSError("generated response lost")

        with patch.object(ManualDecisionReview, "bind_planned_choice", lose_response):
            with self.assertRaises(OSError):
                self.review.start_request(page, request, **inputs, **CONFIRM)
        current = self.row()
        self.assertEqual(current.kind, "reconciliation_required")
        self.assertEqual(current.callback.phase, "start_uncertain")
        self.assertEqual(current.callback.recorded_bytes, 0)
        self.assertIsNone(current.live_percent)
        self.assertFalse(current.can_start)
        with self.assertRaises(ValueError):
            self.review.start_request(page, request, **inputs, **CONFIRM)
        self.review.close_page(page, **CONFIRM)
        self.assertEqual(self.row().kind, "reconciliation_required")

    def test_uncertain_callback_suppresses_percent_until_exact_retry(self):
        page, request = self.start()
        self.review.deliver(page, request, FixtureBrowserCallback(1, "progress", 10, request.expected_bytes))
        callback = FixtureBrowserCallback(2, "progress", 20, request.expected_bytes)
        original = DecisionJournal.record_fixture_stream_signal

        def lose_response(journal, *args, **kwargs):
            original(journal, *args, **kwargs)
            raise OSError("generated response lost")

        with patch.object(DecisionJournal, "record_fixture_stream_signal", lose_response):
            with self.assertRaises(OSError):
                self.review.deliver(page, request, callback)
        current = self.row()
        self.assertEqual(current.kind, "reconciliation_required")
        self.assertIsNone(current.live_percent)
        self.review.deliver(page, request, callback)
        self.assertEqual(self.row().kind, "started")
        self.assertEqual(self.row().live_percent, 2000 / request.expected_bytes)

    def test_new_session_after_cancel_never_inherits_old_request(self):
        page, request = self.start()
        self.review.deliver(page, request, FixtureBrowserCallback(1, "cancel"))
        self.review.close_page(page, **CONFIRM)
        new_page = self.review.open_review(self.row().row, **CONFIRM)
        self.assertIsNot(new_page, page)
        self.assertTrue(self.row().can_prepare)
        self.assertIsNone(self.row().callback)
        self.assertIsNone(self.row().live_percent)
        with self.assertRaises(ValueError):
            self.review.deliver(page, request, FixtureBrowserCallback(1, "cancel"))

    def test_external_review_change_requires_refresh_not_mixed_snapshot(self):
        original = self.review._review.capture
        calls = 0

        def capture():
            nonlocal calls
            snapshot = original()
            calls += 1
            if calls == 1:
                controller = ManualDecisionReview(self.journal, **DEV)
                controller.open_saved_search(snapshot.rows[1], **CONFIRM)
            return snapshot

        with patch.object(self.review._review, "capture", capture):
            with self.assertRaisesRegex(ValueError, "changed during capture"):
                self.review.capture()
        self.assertEqual(self.row(1).row.flag.status, "review_open")
        self.assertFalse(self.row(1).page_registered)
        self.review.attach_open_review(self.row(1).row, **CONFIRM)
        self.assertTrue(self.row(1).can_prepare)


if __name__ == "__main__":
    unittest.main()
