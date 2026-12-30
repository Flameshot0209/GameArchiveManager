"""Explicit generated-only admission, binding and extraction orchestration.

Admission and job binding are separate durable operations, not atomic across
stores. Explicit settlement releases only the exact logical claim of a durably
stopped generated attempt and separately acknowledges the release. Completed
output must be sealed and reverified; a cancelled or failed attempt retains
that outcome and has no verified-output authority. Uncertain
writes block further actions. No OS capacity probe, external paths, restart
adoption or production dispatch.
"""
from dataclasses import dataclass, replace
from threading import Lock, get_ident

from .cooperative_worker_gate import AttemptOwnership, CooperativeWorkerGate
from .extraction_recovery import (ExtractionInspection, _history, _inspect_native_held,
                                  _start_reason, inspect_native_extraction)
from .fixture_managed_review_demo import GeneratedManagedReviewDemo
from .generated_capacity import _GeneratedCapacity, profile_digest
from .native_extraction_source import NativeFixtureExtractionHandoff
from .native_restart_recovery import (NativeRecoveryEvidence, _claim_status, seal_native_recovery_ticket,
                                      validate_prepared_native_recovery_ticket)
from .persistent_job_journal import JobRecord, JobResult, _claim_events
from .persistent_storage_reservations import ReleaseResult
from .storage_reservation import Reservation
from .synthetic_extraction import ExtractionResult, SyntheticExtraction
from .zip_fixture import review_zip_fixture

_DEV = {"development_mode": True}


@dataclass(frozen=True)
class NativeAdmissionReview:
    handoff: NativeFixtureExtractionHandoff
    job_history: tuple
    reservation_preview: object
    volume_view: object
    capacity_evidence: tuple


@dataclass(frozen=True)
class NativeSettlementReview:
    handoff: NativeFixtureExtractionHandoff
    ownership: AttemptOwnership
    job: JobRecord
    reservation: Reservation
    inspection: ExtractionInspection
    release_pending: bool
    job_history: tuple
    reservation_history: tuple


@dataclass(frozen=True)
class NativeSettlementResult:
    review: NativeSettlementReview
    release: ReleaseResult | None
    acknowledgement: JobResult


@dataclass(frozen=True)
class _ExtractionDispatch:
    handoff: NativeFixtureExtractionHandoff
    worker: SyntheticExtraction
    preview: object


class NativeExtractionCoordinator:
    def __init__(self, demo, *, development_mode=False):
        if development_mode is not True or type(demo) is not GeneratedManagedReviewDemo:
            raise PermissionError("Explicit generated-only extraction coordination required.")
        self._runtime_run = demo.runtime_run
        if self._runtime_run is not None:
            self._runtime_run.checked_directory()
        if not demo.unchanged() or demo.reservations.history():
            raise ValueError("Original generated library and empty reservation history required.")
        self._demo = demo
        self._expected_history = ()
        self._gate = None
        self._issued = None
        self._admitted = {}
        self._recovery_tickets = {}
        self._recovery_identities = {}
        self._prepared_recovery = None
        self._workers = {}
        self._results = {}
        self._settlement = None
        # Only releases proved by this exact process may be acknowledged after
        # a known release/ack gap; unknown commits are never adopted here.
        self._released = {}
        self._settled = set()
        self._uncertain = False
        self._uncertain_handoff = None
        self._busy = False
        self._owner = get_ident()
        self._dispatch_lock = Lock()
        self._dispatch = None
        self._dispatch_started = False

    @property
    def busy(self):
        return self._busy

    @property
    def ledger_matches(self):
        if self._runtime_run is not None:
            self._runtime_run.checked_directory()
        return (not self._uncertain and self._demo.demo.library_unchanged()
                and self._demo.reservations.history() == self._expected_history)

    def _check(self):
        if get_ident() != self._owner:
            raise RuntimeError("Generated extraction reviews require the creating thread.")
        if self._busy or not self.ledger_matches:
            raise ValueError("Generated extraction busy or reconciliation required; claims retained.")

    def _mark_uncertain(self, handoff):
        self._uncertain_handoff = handoff
        self._uncertain = True

    def _clear_uncertain(self):
        self._uncertain = False
        self._uncertain_handoff = None

    def preview_admission(self, handoff):
        self._check()
        self._issued = None
        self._prepared_recovery = None
        if (type(handoff) is not NativeFixtureExtractionHandoff or handoff._journal is not self._demo.queue
                or handoff._runtime_run is not self._runtime_run):
            raise ValueError("Exact generated native source and original job queue required.")
        handoff.read()
        observation = handoff._observation()
        if observation.job.state != "queued":
            raise ValueError("Exact queued extraction without a reservation required.")
        demand = handoff.demand
        wanted = {vid for vid, _ in demand.totals}
        evidence = tuple(e for e in self._demo.evidence if e.scope.volume_id in wanted)
        if len(evidence) != len(wanted) or {e.scope.volume_id for e in evidence} != wanted:
            raise ValueError("Exact generated logical capacity scopes required.")
        preview = self._demo.reservations.preview_admission(demand, tuple(e.scope for e in evidence))
        jobs = self._demo.queue.history()
        if handoff._observation() != observation or preview.previous_history != self._expected_history:
            raise ValueError("Generated queue or reservation evidence changed.")
        self._issued = NativeAdmissionReview(handoff, jobs, preview, self._demo.volumes, evidence)
        return self._issued

    def _validate_admission_review(self, review):
        self._check()
        if type(review) is not NativeAdmissionReview or review is not self._issued:
            raise ValueError("Exact current generated admission review required.")
        self._validate_admission_evidence(review)

    def _validate_admission_evidence(self, review):
        handoff = review.handoff
        handoff.read()
        if (self._demo.queue.history() != review.job_history
                or self._demo.volumes != review.volume_view
                or tuple(e for e in self._demo.evidence if e.scope in review.reservation_preview.scopes)
                != review.capacity_evidence or handoff._observation().job.state != "queued"
                or not self.ledger_matches):
            raise ValueError("Generated admission evidence changed; review again.")

    @staticmethod
    def _recovery_profile(review):
        return profile_digest(review.volume_view, review.capacity_evidence)

    def prepare_admission_recovery(self, review, *, confirmed=False):
        """Seal and return a locator before admission; no claim or binding."""
        if confirmed is not True:
            raise PermissionError("Explicit generated recovery locator preparation required.")
        self._validate_admission_review(review)
        self._prepared_recovery = None
        handoff = review.handoff
        if self._gate is None:
            self._gate = CooperativeWorkerGate.create(self._demo.queue, self._demo.reservations, **_DEV, **(
                {} if self._runtime_run is None else {"runtime_run": self._runtime_run}))
        with self._gate.hold():
            self._validate_admission_evidence(review)
            job_id = handoff.demand.job_id
            ticket = self._recovery_tickets.get(job_id)
            if ticket is None:
                ticket = seal_native_recovery_ticket(self._gate, handoff,
                    capacity_profile=self._recovery_profile(review), **_DEV)
                identity = validate_prepared_native_recovery_ticket(self._gate, handoff, ticket,
                    capacity_profile=self._recovery_profile(review), **_DEV)
                self._recovery_tickets[job_id] = ticket
                self._recovery_identities[job_id] = identity
            else:
                # A new review may re-use the exact, still present locator;
                # never silently re-create a missing or replaced saved ticket.
                validate_prepared_native_recovery_ticket(self._gate, handoff, ticket,
                    expected_identity=self._recovery_identities[job_id],
                    capacity_profile=self._recovery_profile(review), **_DEV)
            self._validate_admission_evidence(review)
            self._prepared_recovery = (review, ticket)
            return ticket

    def admission_recovery_prepared(self, review, ticket):
        """Identity-only UI readiness, not admission or verification authority."""
        return (review is not None and ticket is not None and review is self._issued
                and self._prepared_recovery is not None and self._prepared_recovery[0] is review
                and self._prepared_recovery[1] is ticket)

    def confirm_admission(self, review, *, confirmed=False, capacity_authorized=False,
                          recovery_ticket=None, locator_saved=False):
        if confirmed is not True or capacity_authorized is not True:
            raise PermissionError("Explicit generated logical capacity and reservation confirmation required.")
        if locator_saved is not True:
            raise PermissionError("Confirm that the exact recovery locator was saved separately before admission.")
        self._validate_admission_review(review)
        if not self.admission_recovery_prepared(review, recovery_ticket) or self._gate is None:
            raise ValueError("Prepare and save the locator for this exact current admission review first.")
        # Consume the reviewed preparation, including the save attestation, on
        # the first confirmation attempt. A failure requires a fresh review.
        self._issued = None
        self._prepared_recovery = None
        handoff = review.handoff
        with self._gate.hold():
            self._validate_admission_evidence(review)
            validate_prepared_native_recovery_ticket(self._gate, handoff, recovery_ticket,
                expected_identity=self._recovery_identities[handoff.demand.job_id],
                capacity_profile=self._recovery_profile(review), **_DEV)
            # Only this point can begin a durable claim. No ticket write or
            # recovery capability is issued during admission confirmation.
            self._mark_uncertain(handoff)
            result = self._demo.reservations.confirm_admission(review.reservation_preview,
                view=review.volume_view, provider=_GeneratedCapacity(review.capacity_evidence),
                capacity_authorized=True, confirmed=True)
            if not result.decision.admitted:
                if self._demo.reservations.history() != self._expected_history:
                    raise ValueError("Unexpected generated reservation history after deferral.")
                self._clear_uncertain()
                return result
            expected = (*self._expected_history, result.saved)
            if self._demo.reservations.history() != expected or result.saved is None:
                raise ValueError("Unexpected generated reservation history after admission.")
            self._expected_history = expected
            handoff.read()
            if self._demo.queue.history() != review.job_history:
                raise ValueError("Queue changed after admission; claim retained for reconciliation.")
            claim = result.decision.reservation
            transition = self._demo.queue.preview_transition(handoff.demand.job_id, "bind",
                reason="Generated native extraction source " + handoff.evidence.fingerprint,
                reservation_id=claim.reservation_id)
            if transition.previous_history != review.job_history or transition.reservation_history != expected:
                raise ValueError("Binding evidence changed; claim retained for reconciliation.")
            self._demo.queue.confirm(transition, confirmed=True)
            job = handoff._observation().job
            if (job.state != "reserved" or job.reservation_id != claim.reservation_id
                    or self._demo.queue.history() != (*review.job_history, transition.event)
                    or self._demo.reservations.history() != expected):
                raise ValueError("Generated binding unconfirmed; claim retained for reconciliation.")
            self._admitted[handoff.demand.job_id] = handoff
            self._clear_uncertain()
            return result

    def recovery_ticket(self, handoff):
        """Return the existing evidence locator, never a restart capability."""
        if (type(handoff) is not NativeFixtureExtractionHandoff
                or handoff._journal is not self._demo.queue):
            raise ValueError("Exact native generated handoff required.")
        return self._recovery_tickets.get(handoff.demand.job_id)

    def preview_extraction(self, handoff):
        self._check()
        if (type(handoff) is not NativeFixtureExtractionHandoff
                or self._admitted.get(handoff.demand.job_id) is not handoff):
            raise ValueError("Exact native source with confirmed bound claim required.")
        self._workers.pop(handoff.demand.job_id, None)
        worker = SyntheticExtraction.from_native_fixture(self._gate, handoff, **_DEV)
        preview = worker.preview()
        self._workers[handoff.demand.job_id] = worker, preview
        return preview

    def _claim_extraction(self, handoff, preview, *, confirmed=False):
        """Consume an exact review and reserve process ownership before dispatch."""
        if confirmed is not True:
            raise PermissionError("Explicit generated extraction confirmation required.")
        self._check()
        if type(handoff) is not NativeFixtureExtractionHandoff or self._admitted.get(handoff.demand.job_id) is not handoff:
            raise ValueError("Exact admitted native handoff required.")
        record = self._workers.get(handoff.demand.job_id)
        if record is None or record[1] is not preview:
            raise ValueError("Exact current generated extraction preview required.")
        with self._dispatch_lock:
            del self._workers[handoff.demand.job_id]
            self._dispatch = _ExtractionDispatch(handoff, record[0], preview)
            self._dispatch_started = False
            self._busy = True
            return self._dispatch

    def _reject_unstarted(self, dispatch):
        """Disarm only an exact unclaimed dispatch; the queued token cannot run later."""
        with self._dispatch_lock:
            if self._dispatch is not dispatch or self._dispatch_started:
                return False
            self._dispatch = None
            self._busy = False
            return True

    def _run_claimed(self, dispatch, *, on_progress=None, should_cancel=None):
        with self._dispatch_lock:
            if (type(dispatch) is not _ExtractionDispatch or dispatch is not self._dispatch
                    or self._dispatch_started or not self._busy):
                raise ValueError("Exact unstarted generated extraction dispatch required.")
            self._dispatch_started = True
        handoff, preview = dispatch.handoff, dispatch.preview
        try:
            result = dispatch.worker.confirm(preview, confirmed=True, on_progress=on_progress, should_cancel=should_cancel)
            self._results[handoff.demand.job_id] = result
            return result
        except BaseException:
            # A refused preview that wrote nothing can be reviewed again.
            # An unaccounted durable change or unreadable history is blocked.
            self._mark_uncertain(handoff)
            try:
                if (self._demo.queue.history() == preview.job_history
                        and self._demo.reservations.history() == self._expected_history):
                    self._clear_uncertain()
            except Exception:
                pass
            raise
        finally:
            with self._dispatch_lock:
                self._dispatch = None
                self._dispatch_started = False
                self._busy = False

    def confirm_extraction(self, handoff, preview, *, confirmed=False, on_progress=None, should_cancel=None):
        """Synchronous fixture API; graphical callers use the owner-thread controller."""
        dispatch = self._claim_extraction(handoff, preview, confirmed=confirmed)
        return self._run_claimed(dispatch, on_progress=on_progress, should_cancel=should_cancel)

    def inspect(self, handoff):
        self._check()
        if type(handoff) is not NativeFixtureExtractionHandoff or self._admitted.get(handoff.demand.job_id) is not handoff:
            raise ValueError("Exact admitted native handoff required.")
        result = self._results.get(handoff.demand.job_id)
        if result is None:
            raise ValueError("No recorded generated extraction attempt to inspect.")
        return inspect_native_extraction(self._gate, result.ownership, handoff, **_DEV)

    def can_inspect_uncertain(self, handoff):
        """Only the exact process-local handle affected by the uncertain write."""
        return (self._uncertain and not self._busy and self._gate is not None
                and type(handoff) is NativeFixtureExtractionHandoff
                and handoff is self._uncertain_handoff)

    def inspect_uncertain(self, handoff):
        """Read current generated evidence under exclusion without adopting it.

        The current journal may be ahead of the expected histories precisely
        because a commit response was lost. Validate the *observed* histories
        independently and keep the uncertainty flag and prior expectations.
        A sealed completed output, even if found, does not authorize release.
        """
        if get_ident() != self._owner:
            raise RuntimeError("Generated recovery inspection requires the creating thread.")
        if not self.can_inspect_uncertain(handoff) or not self._demo.demo.library_unchanged():
            raise ValueError("Exact uncertain generated job and unchanged library required.")
        with self._gate.hold() as session:
            actual_source = handoff.read_for_gate(self._gate)
            observation = handoff._observation()
            job = observation.job
            jobs, ledger = self._demo.queue._evidence()
            outstanding = self._demo.reservations.outstanding
            if observation.job_revision != len(jobs):
                raise ValueError("Recorded job evidence changed during recovery inspection.")
            claim_status = _claim_status(job, jobs, ledger, outstanding)
            inspection = None
            if job.attempt_id is not None:
                owner = AttemptOwnership(job.demand.job_id, job.reservation_id, job.attempt_id)
                inspection = _inspect_native_held(self._gate, session, owner, handoff)
            if (handoff.read_for_gate(self._gate) != actual_source
                    or handoff._observation() != observation
                    or self._demo.queue._evidence() != (jobs, ledger)
                    or self._demo.reservations.outstanding != outstanding
                    or not self._demo.demo.library_unchanged()
                    or not self.can_inspect_uncertain(handoff)):
                raise ValueError("Recovery evidence changed; inspect again.")
            return NativeRecoveryEvidence(job, claim_status, inspection, len(jobs), len(ledger))

    def can_review_settlement(self, handoff):
        """UI eligibility only, not a claim or output integrity decision."""
        if self._busy or self._uncertain or type(handoff) is not NativeFixtureExtractionHandoff:
            return False
        job_id = handoff.demand.job_id
        result = self._results.get(job_id)
        return (self._admitted.get(job_id) is handoff and job_id not in self._settled
                and type(result) is ExtractionResult
                and result.outcome in ("completed", "cancelled", "failed"))

    def _collect_settlement(self, handoff, session):
        if not self.can_review_settlement(handoff) or not self.ledger_matches:
            raise ValueError("Exact returned stopped generated extraction and unchanged ledger required.")
        result = self._results[handoff.demand.job_id]
        owner = result.ownership
        jobs, ledger = self._demo.queue._evidence()
        job = handoff._observation().job
        if (type(owner) is not AttemptOwnership or job.state != "stopped"
                or job.outcome != result.outcome or job.attempt_id != owner.attempt_id
                or job.reservation_id != owner.reservation_id or job.demand.job_id != owner.job_id):
            raise ValueError("Exact durable stopped outcome required; no repeat settlement.")
        stops = tuple(e for e in jobs if e.action == "stop" and e.record == job)
        claims = _claim_events(ledger, job.demand, owner.reservation_id)
        if len(stops) != 1 or claims[0].action != "admit" or claims[0].revision != job.admission_revision:
            raise ValueError("Exact historical admission and stop required.")
        pending = len(claims) == 1
        if pending:
            if (claims[0].reservation not in self._demo.reservations.outstanding
                    or owner.job_id in self._released):
                raise ValueError("Exact outstanding claim required.")
        elif (len(claims) != 2 or claims[1].action != "release"
                or claims[1].revision <= stops[0].ledger_revision
                or self._released.get(owner.job_id) != claims[1]
                or claims[0].reservation in self._demo.reservations.outstanding):
            raise ValueError("Unproved release gap; reconcile separately.")
        if job.outcome == "completed":
            inspection = _inspect_native_held(self._gate, session, owner, handoff)
            if inspection.status != "validated_complete":
                raise ValueError("Generated output or source needs review: " + str(inspection.reason))
        else:
            # Non-completion settlement does not certify, inspect or delete
            # partial output. Establish the exact returned stopped attempt,
            # original sealed source binding and durable failed/cancelled stop.
            # Any uncertain start, altered source or returned completion receipt refuses.
            histories, start, stopped = _history(session, owner)
            source, payload = handoff.read_for_gate(self._gate)
            archive = review_zip_fixture(payload, **_DEV)
            if (histories != (jobs, ledger) or stopped != stops[0]
                    or start.reason != _start_reason(archive, source)
                    or stopped.reason != "Synthetic ZIP extraction " + job.outcome
                    or result.receipt_path is not None
                    or (job.outcome == "failed") != (result.error is not None)
                    or handoff.read_for_gate(self._gate) != (source, payload)):
                raise ValueError("Exact non-completed generated source, attempt and stop required.")
            inspection = _inspect_native_held(self._gate, session, owner, handoff)
            if (inspection.status != "review_required" or inspection.outcome != job.outcome
                    or inspection.reason != "No durable completed extraction outcome."):
                raise ValueError("Non-completed outcome must not be certified as completed.")
        if self._demo.queue._evidence() != (jobs, ledger) or not self.ledger_matches:
            raise ValueError("Settlement evidence changed during inspection.")
        return NativeSettlementReview(handoff, owner, job, claims[0].reservation,
                                      inspection, pending, jobs, ledger)

    def preview_settlement(self, handoff):
        """Review the exact stopped claim and its outcome without mutating either store."""
        self._check()
        self._settlement = None
        if self._gate is None:
            raise ValueError("No generated extraction attempt to settle.")
        with self._gate.hold() as session:
            self._settlement = self._collect_settlement(handoff, session)
        return self._settlement

    def confirm_settlement(self, review, *, writes_stopped=False, confirmed=False):
        """Explicit stopped-write attestation, then release and acknowledge under exclusion."""
        if writes_stopped is not True or confirmed is not True:
            raise PermissionError("Independent stopped-write attestation and confirmation required.")
        self._check()
        if type(review) is not NativeSettlementReview or review is not self._settlement:
            raise ValueError("Exact current generated settlement review required.")
        self._settlement = None
        with self._gate.hold() as session:
            if self._collect_settlement(review.handoff, session) != review:
                raise ValueError("Settlement evidence changed; review again.")
            owner = review.ownership
            release = None
            self._mark_uncertain(review.handoff)
            try:
                if review.release_pending:
                    release = session.release_stopped(owner.job_id, owner.attempt_id,
                        reason=f"Reviewed stopped generated native extraction: {review.job.outcome}",
                        writes_stopped=True, confirmed=True)
                    saved = release.saved
                    expected = (*review.reservation_history, saved)
                    if (saved.action != "release" or saved.reservation != review.reservation
                            or self._demo.queue._evidence() != (review.job_history, expected)):
                        raise ValueError("Release unconfirmed; reconciliation required.")
                    self._expected_history = expected
                    self._released[owner.job_id] = saved
                if (self._demo.queue._evidence() != (review.job_history, self._expected_history)
                        or not self._demo.demo.library_unchanged()
                        or review.reservation in self._demo.reservations.outstanding):
                    raise ValueError("Settlement evidence changed before acknowledgement.")
                ack = session.acknowledge_release(owner.job_id, owner.attempt_id,
                    reason="Reviewed generated extraction settlement", confirmed=True)
                finished = replace(review.job, state="finished",
                                   release_revision=self._released[owner.job_id].revision)
                if (ack.saved.action != "ack_release" or ack.saved.record != finished
                        or self._demo.queue._evidence() !=
                           ((*review.job_history, ack.saved), self._expected_history)):
                    raise ValueError("Settlement acknowledgement unconfirmed.")
                self._clear_uncertain()
                self._settled.add(owner.job_id)
                return NativeSettlementResult(review, release, ack)
            except Exception:
                # A known release followed by an unchanged job history can be
                # explicitly reviewed again for acknowledgement only. Unknown
                # durable mutations remain blocked, including commit-then-raise.
                try:
                    if (self._demo.queue._evidence() == (review.job_history, self._expected_history)
                            and self._demo.demo.library_unchanged()):
                        self._clear_uncertain()
                except Exception:
                    pass
                raise
