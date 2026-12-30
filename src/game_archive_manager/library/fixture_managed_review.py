"""Development-only presentation/controller for generated manual transfers.

The bridge remains the owner of request identity and callback admission.
This controller joins its explicitly registered process-local receipts to an
immutable saved-review snapshot. Historical rows never become live merely
because a persisted transfer has a matching identifier.
"""
from dataclasses import dataclass
from threading import RLock

from .decision_journal import DecisionJournal
from .fixture_browser_bridge import FixtureBrowserBridge, FixtureCallbackView
from .manual_decision_review import DecisionReviewRow, ManualDecisionReview

_DEV = {"development_mode": True}


@dataclass(frozen=True)
class ManagedReviewProgress:
    row: DecisionReviewRow
    page_registered: bool
    callback: FixtureCallbackView | None
    reconciliation_required: bool

    @property
    def kind(self):
        if self.reconciliation_required:
            return "reconciliation_required"
        if self.callback is not None:
            return self.callback.phase
        if self.row.flag.transfer is not None:
            return "historical"
        return "saved_review"

    @property
    def live_percent(self):
        if (self.reconciliation_required or self.callback is None
                or self.callback.phase not in ("started", "terminal")):
            return None
        return self.callback.reported_percent

    @property
    def can_prepare(self):
        flag = self.row.flag
        return (not self.reconciliation_required and self.page_registered
                and self.callback is None and flag.session_open
                and flag.status == "review_open" and flag.transfer is None)

    @property
    def can_start(self):
        return (not self.reconciliation_required and self.callback is not None
                and self.callback.phase == "prepared" and self.row.flag.session_open)

    @property
    def can_close(self):
        return self.page_registered and self.row.flag.session_open

    @property
    def progress_text(self):
        view = self.callback
        if self.reconciliation_required:
            return "Reconciliation required; " + self.row.historical_progress
        if view is None:
            return "Historical: " + self.row.historical_progress if self.kind == "historical" else self.row.historical_progress
        if view.phase == "prepared":
            return "Prepared fixture request; not started"
        # Do not present planned archive bytes as a browser-reported total.
        if view.reported_total_bytes is None:
            return f"{view.recorded_bytes} bytes recorded; browser total unknown"
        return (f"{view.recorded_bytes} of {view.reported_total_bytes} reported bytes "
                f"({view.reported_percent:.1f}%)")


@dataclass(frozen=True)
class ManagedReviewSnapshot:
    store_id: str
    revision: int
    rows: tuple[ManagedReviewProgress, ...]


class FixtureManagedReview:
    """Own one disposable bridge and expose explicit, exact review actions.

    All methods are generated-fixture only. Captures do not write, dispatch,
    reserve capacity, consult the network or adopt streams across restarts.
    Closing a review window does not remove its registered transfer receipt.
    """
    def __init__(self, journal, *, development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit development-only managed review required.")
        if type(journal) is not DecisionJournal:
            raise ValueError("Exact generated decision journal required.")
        self._journal = journal
        self._review = ManualDecisionReview(journal, **_DEV)
        self._bridge = FixtureBrowserBridge(journal, **_DEV)
        self._pages = {}
        self._requests = {}
        self._lock = RLock()

    def open_review(self, row, *, confirmed=False):
        """Open a saved flag and attach a generated page; never run a new search."""
        with self._lock:
            opened = self._review.open_saved_search(row, confirmed=confirmed)
            return self.attach_open_review(opened, confirmed=confirmed)

    def attach_open_review(self, row, *, confirmed=False):
        """Explicitly attach a current unbound open review, not a transfer."""
        with self._lock:
            page = self._bridge.open_page(row, confirmed=confirmed)
            self._pages[(page.flag_id, page.session_id)] = page
            return page

    def choose_candidate(self, row, candidate_id):
        with self._lock:
            return self._review.choose_candidate(row, candidate_id)

    def plan_choice(self, choice, pending, catalog, artifact, transfer_id, **route):
        with self._lock:
            return self._review.plan_choice(choice, pending, catalog, artifact, transfer_id, **route)

    def prepare_request(self, page, planned, pending, catalog, artifact, reservations, volumes,
                        evidence, *, confirmed=False):
        with self._lock:
            request = self._bridge.prepare_request(page, planned, pending, catalog, artifact,
                reservations, volumes, evidence, confirmed=confirmed)
            self._requests[page] = request
            return request

    def discard_prepared(self, page, request, *, confirmed=False):
        with self._lock:
            self._bridge.discard_prepared(page, request, confirmed=confirmed)
            del self._requests[page]

    def revalidate_prepared_progress(self, page, request, pending, catalog, artifact, reservations,
                                     volumes, evidence, *, confirmed=False):
        with self._lock:
            return self._bridge.revalidate_prepared_progress(page, request, pending, catalog, artifact,
                reservations, volumes, evidence, confirmed=confirmed)

    def start_request(self, page, request, pending, catalog, artifact, reservations, volumes,
                      evidence, *, confirmed=False):
        with self._lock:
            return self._bridge.start_request(page, request, pending, catalog, artifact,
                reservations, volumes, evidence, confirmed=confirmed)

    def deliver(self, page, request, callback):
        with self._lock:
            return self._bridge.deliver(page, request, callback)

    def close_page(self, page, *, confirmed=False):
        with self._lock:
            changed = self._bridge.close_page(page, confirmed=confirmed)
            if changed.flag.transfer is None:
                self._requests.pop(page, None)
            return changed

    def _current(self, progress):
        if type(progress) is not ManagedReviewProgress:
            raise ValueError("Exact displayed managed review required.")
        current = next((item for item in self.capture().rows
                        if item.row.flag.flag_id == progress.row.flag.flag_id), None)
        if current != progress or current.reconciliation_required:
            raise ValueError("Managed review changed or needs reconciliation; refresh explicitly.")
        return current

    def verify_completion(self, progress, reviewed, pending, catalog, artifact, *,
                          expected_sha256, writes_stopped=False, confirmed=False):
        """Verify generated bytes only after an exact received completion callback."""
        if confirmed is not True:
            raise PermissionError("Explicit generated verification required.")
        with self._lock:
            item = self._current(progress)
            flag, callback = item.row.flag, item.callback
            if (callback is None or callback.phase != "terminal" or callback.last_action != "complete"
                    or flag.status not in ("verification_pending", "extraction_intent_ready")
                    or flag.transfer is None or flag.transfer.planned_intent is None):
                raise ValueError("Exact completed generated request receipt required.")
            route = flag.transfer.planned_intent
            return self._journal.verify_fixture_completion(flag.flag_id, flag.session_id,
                callback.request.transfer_id, reviewed, pending, catalog, artifact,
                expected_sha256=expected_sha256, writes_stopped=writes_stopped,
                staging_volume_id=route.staging_volume_id, destination_volume_id=route.destination_volume_id,
                expected_revision=item.row.revision, **_DEV)

    def prepare_queue(self, progress, journal, *, confirmed=False):
        """Bind the verified generated intent to one queue; never insert a job."""
        with self._lock:
            item = self._current(progress)
            return self._journal.prepare_fixture_queue(item.row.flag.flag_id, journal,
                expected_revision=item.row.revision, confirmed=confirmed, **_DEV)

    def reconcile_queue(self, progress, journal, *, confirmed=False):
        """Record or reconcile one exact queued job; never dispatch or reserve."""
        with self._lock:
            item = self._current(progress)
            return self._journal.reconcile_fixture_queue(item.row.flag.flag_id, journal,
                expected_revision=item.row.revision, confirmed=confirmed, **_DEV)

    def capture(self):
        """Read one revision consistently; ask for refresh if an external write races it."""
        with self._lock:
            snapshot = self._review.capture()
            rows = []
            for row in snapshot.rows:
                flag = row.flag
                page = self._pages.get((flag.flag_id, flag.session_id))
                request = self._requests.get(page)
                callback = None
                reconciliation = False
                if request is not None:
                    try:
                        callback = self._bridge.inspect(page, request)
                    except ValueError:
                        # A formerly registered request no longer matches durable
                        # evidence; do not silently fall back to a live percentage.
                        reconciliation = True
                    else:
                        if callback.journal_revision != snapshot.revision:
                            raise ValueError("Review changed during capture; refresh explicitly.")
                        reconciliation = callback.reconciliation_required
                elif flag.status == "transferring":
                    # Persisted progress does not prove this process owns a live request.
                    reconciliation = True
                rows.append(ManagedReviewProgress(row, page is not None, callback, reconciliation))
            if self._review.capture() != snapshot:
                raise ValueError("Review changed during capture; refresh explicitly.")
            return ManagedReviewSnapshot(snapshot.store_id, snapshot.revision, tuple(rows))
