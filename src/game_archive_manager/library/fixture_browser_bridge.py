"""Synthetic request ownership and callback bridge for a manual review session.

No browser, network, filesystem transfer, source URL, real storage admission,
production integration or worker dispatch. Handles are process-local object
identities for a generated callback producer, not authentication credentials.
Persisted stream receipts remain historical: a new bridge cannot adopt a live
request from a prior bridge after restart. Actual browser identity remains a
separate security/acceptance requirement.
"""
from dataclasses import dataclass, replace
from threading import RLock
from uuid import uuid4

from .decision_journal import (DecisionJournal, FixtureTransferSignal, FixtureStreamIdentity,
    FixtureTransferPreview, FixtureTransferCapacityReview, VerifiedExtractionIntent)
from .manual_decision_review import (DecisionReviewRow, ManualDecisionReview, PlannedManualChoice,
    ManualCandidateChoice)

_MAX_HANDLES = 128  # Bound one disposable bridge; never recycle a stale handle.
_MAX_SEQUENCE = 10000
_DEV = {"development_mode": True}


@dataclass(frozen=True, eq=False)
class FixtureReviewPage:
    """One generated page in its own generated profile, not a real Qt object."""
    profile_id: str
    page_id: str
    store_id: str
    flag_id: str
    session_id: str


@dataclass(frozen=True, eq=False)
class FixtureBrowserRequest:
    request_id: str
    page: FixtureReviewPage
    transfer_id: str
    candidate_id: str
    expected_bytes: int


@dataclass(frozen=True)
class FixtureBrowserCallback:
    sequence: int
    action: str
    received_bytes: int | None = None
    reported_total_bytes: int | None = None


@dataclass(frozen=True)
class FixtureCallbackView:
    request: FixtureBrowserRequest
    phase: str
    journal_status: str
    journal_revision: int
    session_open: bool
    recorded_bytes: int
    reported_total_bytes: int | None
    last_sequence: int
    last_action: str | None
    reconciliation_required: bool

    @property
    def reported_percent(self):
        # The generated archive plan knows its size; that is NOT the total that
        # a browser reported. Keep unknown reports indeterminate.
        if self.reported_total_bytes is None or self.reconciliation_required:
            return None
        return 100 * self.recorded_bytes / self.reported_total_bytes


@dataclass
class _PageState:
    handle: FixtureReviewPage
    closed: bool = False
    request: FixtureBrowserRequest | None = None


@dataclass
class _RequestState:
    handle: FixtureBrowserRequest
    planned: PlannedManualChoice
    capacity: FixtureTransferCapacityReview
    phase: str = "prepared"
    stream: FixtureStreamIdentity | None = None
    last_callback: FixtureBrowserCallback | None = None
    pending_callback: FixtureBrowserCallback | None = None
    reported_total: int | None = None


class FixtureBrowserBridge:
    """Explicitly stage, confirm and route one generated request per page.

    Fresh capacity reviews are advisory only; no reservation or actual I/O is
    performed. A volatile raw-callback receipt preserves unknown totals and
    permits exact retry after a lost response; the durable ordered stream is
    still the authoritative historical record of fixture transfer bytes.
    """
    def __init__(self, journal, *, development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit development-only fixture browser bridge required.")
        if type(journal) is not DecisionJournal:
            raise ValueError("Exact generated decision journal required.")
        self._journal = journal
        self._controller = ManualDecisionReview(journal, **_DEV)
        self._pages = {}
        self._requests = {}
        self._lock = RLock()

    @staticmethod
    def _confirm(value):
        if value is not True:
            raise PermissionError("Explicit fixture browser action required.")

    def _page(self, page):
        if type(page) is not FixtureReviewPage or page not in self._pages:
            raise ValueError("Foreign or unregistered fixture page object.")
        return self._pages[page]

    def _request(self, page, request):
        self._page(page)
        if (type(request) is not FixtureBrowserRequest or request not in self._requests
                or request.page is not page):
            raise ValueError("Foreign or unregistered fixture request object.")
        return self._requests[request]

    def _row(self, page):
        view = self._controller.capture()
        row = next((r for r in view.rows if r.flag.flag_id == page.flag_id), None)
        if (row is None or row.store_id != page.store_id or row.flag.session_id != page.session_id):
            raise ValueError("Fixture review session changed or was superseded.")
        return row

    def _unbound(self, page):
        state = self._page(page)
        row = self._row(page)
        if (state.closed or not row.flag.session_open or row.flag.status != "review_open"
                or row.flag.transfer is not None):
            raise ValueError("Exact still-open unbound fixture review required.")
        return row

    def open_page(self, row, *, confirmed=False):
        """Attach one generated page to the exact current unbound review row."""
        self._confirm(confirmed)
        with self._lock:
            if type(row) is not DecisionReviewRow or row.store_id != self._journal.store_id:
                raise ValueError("Exact current fixture review row required.")
            if len(self._pages) >= _MAX_HANDLES:
                raise ValueError("Disposable fixture page capacity reached.")
            current = next((r for r in self._controller.capture().rows if r.flag.flag_id == row.flag.flag_id), None)
            if (current != row or not row.flag.session_open or row.flag.status != "review_open"
                    or row.flag.session_id is None or row.flag.transfer is not None):
                raise ValueError("Exact current open unbound fixture review required.")
            if any(p.flag_id == row.flag.flag_id and p.session_id == row.flag.session_id for p in self._pages):
                raise ValueError("Fixture page already registered for this review session.")
            page = FixtureReviewPage(str(uuid4()), str(uuid4()), row.store_id, row.flag.flag_id, row.flag.session_id)
            self._pages[page] = _PageState(page)
            return page

    @staticmethod
    def _route(planned):
        intent = planned.preview.planned_intent
        return dict(staging_volume_id=intent.staging_volume_id, destination_volume_id=intent.destination_volume_id)

    def _capacity(self, planned, pending, catalog, artifact, reservations, volumes, evidence):
        return self._controller.review_capacity(planned, pending, catalog, artifact, reservations,
            volumes, evidence, **self._route(planned))

    def prepare_request(self, page, planned, pending, catalog, artifact, reservations, volumes, evidence,
                        *, confirmed=False):
        """Prepare a generated request without recording a transfer or claiming storage."""
        self._confirm(confirmed)
        with self._lock:
            current = self._unbound(page)
            ps = self._page(page)
            if ps.request is not None or len(self._requests) >= _MAX_HANDLES:
                raise ValueError("Discard the prior prepared request or open a new disposable bridge.")
            if (type(planned) is not PlannedManualChoice or type(planned.choice) is not ManualCandidateChoice
                    or type(planned.preview) is not FixtureTransferPreview
                    or type(planned.preview.planned_intent) is not VerifiedExtractionIntent
                    or planned.choice.row != current):
                raise ValueError("Exact current page-bound fixture transfer plan required.")
            capacity = self._capacity(planned, pending, catalog, artifact, reservations, volumes, evidence)
            if capacity.status != "advisory_fits":
                raise ValueError("Fixture capacity is unknown or insufficient; leave request unprepared.")
            intent = planned.preview.planned_intent
            request = FixtureBrowserRequest(str(uuid4()), page, intent.transfer_id,
                                            planned.preview.candidate_id, intent.archive_bytes)
            self._requests[request] = _RequestState(request, planned, capacity)
            ps.request = request
            return request

    def discard_prepared(self, page, request, *, confirmed=False):
        """Revoke only an unbound request; never infer that an uncertain start stopped."""
        self._confirm(confirmed)
        with self._lock:
            state = self._request(page, request)
            self._unbound(page)
            if state.phase not in ("prepared", "start_uncertain") or self._page(page).request is not request:
                raise ValueError("Only the current unbound fixture request can be discarded.")
            state.phase = "revoked"
            self._page(page).request = None

    def revalidate_prepared_progress(self, page, request, pending, catalog, artifact,
                                     reservations, volumes, evidence, *, confirmed=False):
        """Refresh only unrelated registered byte progress, after exact evidence comparison.

        Used by the explicit native review/link and receipt flows.
        The ordinary prepared start remains revision-strict until the native
        adapter proves permitted drift; no durable reservation,
        transfer binding, candidate change or external session adoption occurs here.
        """
        self._confirm(confirmed)
        with self._lock:
            state = self._request(page, request)
            row = self._unbound(page)
            old = state.planned
            if (state.phase != "prepared" or self._page(page).request is not request
                    or replace(old.choice.row, revision=row.revision) != row
                    or not self._journal.only_unrelated_stream_progress_since(
                        page.flag_id, old.choice.row.revision, expected_revision=row.revision, **_DEV)):
                raise ValueError("Prepared fixture review changed beyond unrelated byte progress.")
            choice = self._controller.choose_candidate(row, request.candidate_id)
            if choice.candidate != old.choice.candidate:
                raise ValueError("Prepared fixture candidate changed.")
            planned = self._controller.plan_choice(choice, pending, catalog, artifact,
                request.transfer_id, **self._route(old))
            if planned.preview != replace(old.preview, decision_revision=row.revision):
                raise ValueError("Prepared fixture plan changed.")
            capacity = self._capacity(planned, pending, catalog, artifact, reservations, volumes, evidence)
            if capacity.status != "advisory_fits" or capacity != replace(state.capacity, preview=planned.preview):
                raise ValueError("Prepared fixture capacity changed.")
            if self._row(page) != row:
                raise ValueError("Fixture review changed during revalidation.")
            state.planned, state.capacity = planned, capacity
            return self._view(state, row)

    def start_request(self, page, request, pending, catalog, artifact, reservations, volumes, evidence,
                      *, confirmed=False):
        """Explicit synthetic start: revalidate exact advisory review and atomically bind stream.

        No call to a browser accept(), transport, OS or reservation admission.
        If the commit response is uncertain, do not retry or auto-adopt a stream.
        """
        self._confirm(confirmed)
        with self._lock:
            state = self._request(page, request)
            row = self._unbound(page)
            if (state.phase != "prepared" or self._page(page).request is not request
                    or row != state.planned.choice.row):
                raise ValueError("Prepared fixture request changed; review explicitly again.")
            fresh = self._capacity(state.planned, pending, catalog, artifact, reservations, volumes, evidence)
            if fresh != state.capacity or fresh.status != "advisory_fits":
                raise ValueError("Fixture capacity evidence changed; discard and prepare again.")
            state.phase = "start_uncertain"
            bound = self._controller.bind_planned_choice(state.planned, pending, catalog, artifact,
                confirmed=True, register_stream=True, **self._route(state.planned))
            transfer = bound.flag.transfer
            if (transfer is None or transfer.stream is None or transfer.transfer_id != request.transfer_id
                    or transfer.candidate_id != request.candidate_id
                    or transfer.planned_intent != state.planned.preview.planned_intent):
                raise ValueError("Unexpected bound fixture stream receipt; reconcile without retrying.")
            state.stream = transfer.stream.identity
            state.phase = "started"
            return self._view(state, bound)

    def _bound(self, state):
        row = self._row(state.handle.page)
        transfer = row.flag.transfer
        if (state.stream is None or transfer is None or transfer.stream is None
                or transfer.stream.identity != state.stream or transfer.planned_intent != state.planned.preview.planned_intent):
            raise ValueError("Exact registered fixture stream unavailable; reconcile without adopting another request.")
        return row

    @staticmethod
    def _callback_signal(state, callback):
        if (type(callback) is not FixtureBrowserCallback or type(callback.sequence) is not int
                or not 1 <= callback.sequence <= _MAX_SEQUENCE or type(callback.action) is not str
                or callback.action not in ("progress", "complete", "cancel", "fail")):
            raise ValueError("Invalid generated callback or sequence.")
        if callback.action in ("cancel", "fail"):
            if callback.received_bytes is not None or callback.reported_total_bytes is not None:
                raise ValueError("Termination callback cannot change byte counts.")
            return FixtureTransferSignal(state.stream, callback.sequence, callback.action)
        expected = state.handle.expected_bytes
        if (type(callback.received_bytes) is not int or not 0 <= callback.received_bytes <= expected
                or (callback.reported_total_bytes is not None and (type(callback.reported_total_bytes) is not int
                    or callback.reported_total_bytes != expected))
                or (state.reported_total is not None and callback.reported_total_bytes != state.reported_total)
                or (callback.action == "complete" and callback.received_bytes != expected)):
            raise ValueError("Generated callback byte counts conflict with reviewed plan or prior reported total.")
        last = state.last_callback
        if last is not None and last.received_bytes is not None and callback.received_bytes < last.received_bytes:
            raise ValueError("Generated callback byte count regressed.")
        # Historical journal total is the expected generated byte count, never a
        # fabricated browser total. This process-local view retains the raw report.
        return FixtureTransferSignal(state.stream, callback.sequence, callback.action,
                                     callback.received_bytes, expected)

    def deliver(self, page, request, callback):
        """Accept only exact registered synthetic callbacks, including after page close.

        On response loss, retry the SAME raw callback; do not translate two raw
        observations to the same normalized journal event. Other changes require
        explicit reconciliation. Never auto-attach persisted streams on restart.
        """
        with self._lock:
            state = self._request(page, request)
            if state.phase not in ("started", "terminal"):
                raise ValueError("Fixture request has not received an exact start receipt.")
            row = self._bound(state)
            stream = row.flag.transfer.stream
            # Validate types before equality (e.g. bool must not alias int).
            signal = self._callback_signal(state, callback)
            if callback == state.last_callback and state.pending_callback is None:
                if stream.last_signal != signal:
                    raise ValueError("Historical fixture stream advanced; reconcile without replay.")
                return self._view(state, row)
            prior = 0 if state.last_callback is None else state.last_callback.sequence
            if (state.phase != "started" or callback.sequence != prior + 1
                    or (state.pending_callback is not None and callback != state.pending_callback)):
                raise ValueError("Callback is stale, conflicting, terminal or out of sequence.")
            if (stream.last_sequence != prior and (state.pending_callback != callback
                    or stream.last_signal != signal)):
                raise ValueError("Historical stream changed outside this fixture request; reconcile.")
            state.pending_callback = callback
            self._journal.record_fixture_stream_signal(signal, expected_revision=row.revision, **_DEV)
            state.last_callback = callback
            state.pending_callback = None
            if callback.action in ("progress", "complete"):
                state.reported_total = callback.reported_total_bytes
            if callback.action in ("complete", "cancel", "fail"):
                state.phase = "terminal"
            return self._view(state, self._bound(state))

    def close_page(self, page, *, confirmed=False):
        """Close before start as defer; after start retain the exact recorded stream."""
        self._confirm(confirmed)
        with self._lock:
            ps = self._page(page)
            if ps.closed:
                raise ValueError("Fixture review page already closed.")
            row = self._row(page)
            if not row.flag.session_open:
                raise ValueError("Recorded fixture review already closed; reconcile explicitly.")
            changed = self._controller.close_saved_search(row, confirmed=True)
            ps.closed = True
            if ps.request is not None and changed.flag.transfer is None:
                self._requests[ps.request].phase = "revoked"
                ps.request = None
            return changed

    def inspect(self, page, request):
        """No journal mutation, no external probing; return historical/volatile evidence."""
        with self._lock:
            state = self._request(page, request)
            row = self._bound(state) if state.stream is not None else self._row(page)
            return self._view(state, row)

    @staticmethod
    def _view(state, row):
        # Do not attribute journal bytes to a request that never received its
        # exact registration receipt (even after an uncertain start).
        transfer = row.flag.transfer if state.stream is not None else None
        last = state.last_callback
        pending = state.pending_callback is not None
        current_sequence = 0 if transfer is None or transfer.stream is None else transfer.stream.last_sequence
        local_sequence = 0 if last is None else last.sequence
        reconciliation = (state.phase == "start_uncertain" or pending
            or (state.stream is not None and current_sequence != local_sequence)
            or (state.phase == "prepared" and row != state.planned.choice.row))
        return FixtureCallbackView(state.handle, state.phase, row.flag.status, row.revision,
            row.flag.session_open, 0 if transfer is None else transfer.received_bytes,
            state.reported_total, current_sequence,
            None if transfer is None or transfer.stream is None or transfer.stream.last_signal is None
                else transfer.stream.last_signal.action, reconciliation)
