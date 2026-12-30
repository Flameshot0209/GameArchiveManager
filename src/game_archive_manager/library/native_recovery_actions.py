"""Reviewed recovery operations on the original, generated-only extraction queue.

The job and capacity ledgers have independent transactions. Each durable boundary
must be recognizable after a lost response. Never infer quiescence from a lock,
release twice, adopt partial bytes, or dispatch another queue item.
"""
from dataclasses import asdict, dataclass, replace
from hashlib import sha256

from .dual_engine_planner import plan_dual_engine
from .extraction_recovery import _start_reason
from .generated_capacity import _DEST, _STAGE, _GeneratedCapacity, generated_storage, profile_digest
from .persistent_job_journal import _claim_events
from .persistent_storage_reservations import _json
from .storage_reservation import _evaluate_budget
from .synthetic_extraction import SyntheticExtraction
from .zip_fixture import review_zip_fixture


@dataclass(frozen=True)
class RecoveryStep:
    action: str
    review_sha256: str
    reservation_id: str | None
    available_bytes: int | None


# The panel derives its action text locally. Never execute a label from a file.
STEPS = {
    "reserve": ("Reserve storage", "Reserve the reviewed logical space and bind it to this queued job."),
    "bind": ("Link existing reservation", "Attach the one matching outstanding claim without reserving space again."),
    "extract": ("Extract to a new folder", "Read the verified archive from the beginning. Keep every earlier folder."),
    "interrupt": ("Close interrupted attempt", "Record this attempt as interrupted. Release and acknowledge its storage. "
                  "Keep partial files unverified. A new attempt requires a separate decision."),
    "settle": ("Release stopped job", "Release and acknowledge this stopped job's reservation. Preserve its recorded outcome."),
    "ack_incomplete": ("Record existing release", "Acknowledge this recorded release only. Keep the incomplete outcome."),
    "retry": ("Queue a fresh attempt", "Return this job to the end of the queue and reserve its reviewed logical space. "
              "Extraction requires a separate decision."),
}
CAPACITY_STEPS = frozenset({"reserve", "retry"})
_PENDING = "recorded release, acknowledgement pending"
_HELD = "matching outstanding claim"
_DONE = "recorded release acknowledged"
_UNBOUND = "unbound outstanding claim"
_NONCOMPLETE = frozenset({"failed", "interrupted", "cancelled"})
_BIND_REASON = "Generated native extraction source "


def _step(frame, state, action, reservation_id=None, available=None):
    # A new commit anywhere in these stores invalidates an operator's review,
    # even if the displayed target and its revision happen to look the same.
    material = {
        "purpose": "generated-extraction-recovery-v1",
        "action": action, "available": available, "reservation": reservation_id,
        "ticket": str(frame.ticket.path), "digest": frame.ticket.sha256,
        "identity": frame.identity, "decision_revision": state.observation.decision_revision,
        "source": state.actual[0].fingerprint, "job": asdict(state.report.job),
        "jobs": [asdict(e) for e in state.jobs], "ledger": [asdict(e) for e in state.ledger],
    }
    digest = sha256(_json(material).encode("utf-8")).hexdigest()
    return RecoveryStep(action, digest, reservation_id, available), None


def _capacity(frame, state):
    """Use only the original fixture's logical model. No native capacity inference."""
    job = state.report.job
    view, samples = generated_storage()
    wanted = {vid for vid, _ in job.demand.totals}
    samples = tuple(s for s in samples if s.scope.volume_id in wanted)
    if (wanted != {_DEST} or job.demand.download.volume_id != _STAGE or len(samples) != 1
            or frame.capacity_profile != profile_digest(view, samples)):
        return None
    # Retained output and failed staging bytes never become free merely because
    # a previous logical reservation was released. Charge their full original
    # budgets conservatively, once per released attempt that actually started.
    started = {e.record.reservation_id for e in state.jobs if e.action == "start"}
    retained = sum(dict(e.reservation.totals).get(_DEST, 0) for e in state.ledger
                   if e.action == "release" and e.reservation.reservation_id in started)
    reading = samples[0].reading
    if reading is None or samples[0].reason is not None:
        return None
    reading = replace(reading, caller_available_bytes=max(0, reading.caller_available_bytes - retained),
                      volume_free_bytes=max(0, reading.volume_free_bytes - retained))
    samples = (replace(samples[0], reading=reading),)
    status, rows = _evaluate_budget(job.demand, samples, state.outstanding,
                                    frame.gate._reservations.store.safety_floor_bytes)
    if not view.snapshot.complete or status != "reserved":
        return None
    return view, samples, rows[0].available_for_job_bytes


def _admission_step(frame, state, action):
    capacity = _capacity(frame, state)
    if capacity is None:
        return None, ("Storage review deferred. The original generated capacity profile is missing, "
                      "has changed, or has insufficient space. No new reservation is authorized.")
    return _step(frame, state, action, available=capacity[2])


def _incomplete(inspection):
    return (inspection is not None and inspection.status == "review_required"
            and inspection.reason == "No durable completed extraction outcome.")


def propose_step(frame, state):
    """Derive at most one permissible next action from the held observation."""
    job, claim, inspection = state.report.job, state.report.claim_status, state.report.inspection
    source = state.actual[0]
    own = [e for e in state.jobs if e.record.demand.job_id == job.demand.job_id]
    enqueue = next(e for e in reversed(own) if e.action in ("queue", "retry"))
    recent = [e for e in state.ledger if e.reservation.demand.job_id == job.demand.job_id
              and e.revision > enqueue.ledger_revision]
    conflict = (None, "Conflicting claim or attempt history. Retain all evidence for review.")
    if job.state == "queued":
        if claim == "none outstanding" and not recent:
            return _admission_step(frame, state, "reserve")
        if (claim == _UNBOUND and len(recent) == 1 and recent[0].action == "admit"
                and recent[0].reservation.demand == job.demand
                and recent[0].reservation in state.outstanding
                and not any(e.record.reservation_id == recent[0].reservation.reservation_id for e in state.jobs)):
            return _step(frame, state, "bind", recent[0].reservation.reservation_id)
        return conflict
    if job.state == "cancelled":
        return None, "The queued job was cancelled. No recovery action is pending."
    if (not recent or recent[0].action != "admit" or recent[0].revision != job.admission_revision
            or tuple(recent) != _claim_events(state.ledger, job.demand, job.reservation_id)):
        return conflict
    bound = [e for e in own if e.record.reservation_id == job.reservation_id and e.action == "bind"]
    if len(bound) != 1 or bound[0].reason != _BIND_REASON + source.fingerprint:
        return conflict
    if job.state == "reserved":
        if claim != _HELD:
            return conflict
        plan = plan_dual_engine(frame.gate._journal, development_mode=True)
        if plan.blockers or not plan.proposed or plan.proposed[0].job != job:
            return None, "Waiting for the earlier queue entry or unresolved claim. This job cannot skip the queue."
        return _step(frame, state, "extract", job.reservation_id)
    if job.attempt_id is None:
        return conflict
    attempt = [e for e in own if e.record.attempt_id == job.attempt_id]
    if (not attempt or attempt[0].action != "start"
            or attempt[0].reason != _start_reason(review_zip_fixture(state.actual[1], development_mode=True), source)):
        return conflict
    if job.state == "started":
        if claim == _HELD and _incomplete(inspection):
            return _step(frame, state, "interrupt", job.reservation_id)
        return conflict
    if job.outcome == "completed":
        if inspection is None or inspection.status != "validated_complete":
            return None, "Completed output could not be verified. No reservation or job change is available."
    elif job.outcome in _NONCOMPLETE:
        stops = [e for e in attempt if e.action == "stop"]
        if (not _incomplete(inspection) or len(stops) != 1
                or stops[0].reason != "Synthetic ZIP extraction " + job.outcome):
            return conflict
    else:
        return conflict
    if job.state == "stopped":
        if claim == _HELD:
            return _step(frame, state, "settle", job.reservation_id)
        if claim == _PENDING:
            if job.outcome == "completed":
                return None, None  # Existing completion-only acknowledgement flow.
            return _step(frame, state, "ack_incomplete", job.reservation_id)
    if job.state == "finished" and claim == _DONE:
        if job.outcome in ("failed", "interrupted"):
            return _admission_step(frame, state, "retry")
        if job.outcome == "cancelled":
            return None, "Cancelled. Any partial files are retained and unverified."
        return None, "Finished. The completed output and the recorded release have been verified."
    return conflict


def _after(frame, before, *, jobs=(), ledger=()):
    """Check every independent commit before considering a subsequent action."""
    after = frame.inspect()
    if (after.actual != before.actual or after.observation.decision_revision != before.observation.decision_revision
            or after.jobs != (*before.jobs, *jobs) or after.ledger != (*before.ledger, *ledger)):
        raise ValueError("Recovery result uncertain. Inspect the saved locator again.")
    return after


def _transition(frame, state, action, reason, **kwargs):
    journal = frame.gate._journal
    plan = journal.preview_transition(state.report.job.demand.job_id, action, reason=reason, **kwargs)
    if (plan.previous_history != state.jobs or plan.reservation_history != state.ledger
            or frame.inspect() != state):
        raise ValueError("Reviewed job or reservation history changed.")
    result = journal.confirm(plan, confirmed=True)
    if result.saved != plan.event:
        raise ValueError("Unconfirmed journal transition. Inspect again.")
    return _after(frame, state, jobs=(result.saved,))


def _require_next(state, action):
    step = state.report.next_step
    if step is None or step.action != action:
        raise ValueError("Expected recovery boundary unavailable. Keep evidence and inspect again.")
    return step


def _prepare(frame, state, action):
    if action == "retry":
        state = _transition(frame, state, "retry", "Explicit fresh generated extraction after restart")
        _require_next(state, "reserve")
    if action in CAPACITY_STEPS:
        step = _require_next(state, "reserve")
        capacity = _capacity(frame, state)
        if capacity is None or capacity[2] != step.available_bytes:
            raise ValueError("Generated capacity review changed.")
        view, evidence, _ = capacity
        reservations = frame.gate._reservations
        plan = reservations.preview_admission(state.report.job.demand, tuple(e.scope for e in evidence))
        if plan.previous_history != state.ledger or frame.inspect() != state:
            raise ValueError("Generated demand or reservation evidence changed.")
        result = reservations.confirm_admission(plan, view=view, provider=_GeneratedCapacity(evidence),
                                                capacity_authorized=True, confirmed=True)
        if not result.decision.admitted or result.saved is None:
            raise ValueError("Storage was deferred. Inspect the queued job again.")
        state = _after(frame, state, ledger=(result.saved,))
        if _require_next(state, "bind").reservation_id != result.saved.reservation.reservation_id:
            raise ValueError("Unexpected reservation. Inspect again before binding.")
    claim_id = _require_next(state, "bind").reservation_id
    linked = _transition(frame, state, "bind", _BIND_REASON + state.actual[0].fingerprint,
                         reservation_id=claim_id)
    if (linked.report.job.state != "reserved" or linked.report.job.reservation_id != claim_id
            or linked.report.claim_status != _HELD):
        raise ValueError("Reservation binding unconfirmed. Inspect again.")
    return linked


def _close(frame, state, action):
    job = state.report.job
    if action == "interrupt":
        result = frame.held.recover_interrupted(job.demand.job_id, job.attempt_id,
            reason="Synthetic ZIP extraction interrupted", confirmed=True, writes_stopped=True)
        state = _after(frame, state, jobs=(result.saved,))
        _require_next(state, "settle")
        if state.report.job.outcome != "interrupted":
            raise ValueError("Unexpected interruption outcome.")
    if action != "ack_incomplete":
        _require_next(state, "settle")
        if frame.inspect() != state:
            raise ValueError("Source, output or claim changed. Keep the reservation.")
        release = frame.held.release_stopped(job.demand.job_id, job.attempt_id,
            reason="Reviewed generated restart settlement " + state.report.job.outcome,
            confirmed=True, writes_stopped=True)
        if release.saved.reservation.reservation_id != job.reservation_id:
            raise ValueError("Release could not be confirmed. Inspect again.")
        state = _after(frame, state, ledger=(release.saved,))
        if state.report.acknowledgement_review_sha256 is not None:
            return frame.acknowledge(state, state.report.acknowledgement_review_sha256)
    _require_next(state, "ack_incomplete")
    if frame.inspect() != state:
        raise ValueError("Incomplete attempt history changed. Inspect again.")
    ack = frame.held.acknowledge_release(job.demand.job_id, job.attempt_id,
                                        reason="Acknowledge released incomplete generated attempt", confirmed=True)
    final = _after(frame, state, jobs=(ack.saved,))
    if (final.report.job.state != "finished" or final.report.job.outcome != state.report.job.outcome
            or final.report.claim_status != _DONE or not _incomplete(final.report.inspection)):
        raise ValueError("Incomplete attempt acknowledgement uncertain. Inspect again.")
    return final.report


def _extract(frame, state, on_progress, should_cancel):
    """Run the ordinary bounded writer under the same uninterrupted gate."""
    job = state.report.job
    worker = SyntheticExtraction(frame.gate, job.demand.job_id, state.actual[1], development_mode=True)
    worker._source, worker._native_handoff = state.actual[0], frame.verifier
    plan = worker._preview_held(frame.held)
    if (plan.job != job or plan.job_history != state.jobs or plan.reservation_history != state.ledger
            or frame.inspect() != state):
        raise ValueError("Extraction review changed. No new attempt authorized.")
    result = worker._confirm_held(frame.held, plan, on_progress, should_cancel)
    after = frame.inspect()
    history = after.jobs[len(state.jobs):]
    if (after.actual != state.actual or after.ledger != state.ledger
            or after.jobs[:len(state.jobs)] != state.jobs or [e.action for e in history] != ["start", "stop"]
            or after.report.job.attempt_id != result.ownership.attempt_id
            or after.report.job.reservation_id != job.reservation_id
            or after.report.job.outcome != result.outcome or after.report.job.state != "stopped"):
        raise ValueError("New attempt result uncertain. Inspect again.")
    _require_next(after, "settle")
    return after.report


def apply_step(frame, action, digest, *, capacity_authorized, on_progress, should_cancel):
    if type(action) is not str or action not in STEPS:
        raise ValueError("Unknown generated recovery action.")
    if capacity_authorized is not (action in CAPACITY_STEPS):
        raise PermissionError("Explicit logical capacity authorization is required only for reserve or retry.")
    if any(callback is not None and (action != "extract" or not callable(callback))
           for callback in (on_progress, should_cancel)):
        raise ValueError("Only extraction accepts progress or cancellation callbacks.")
    frame.held._idle()
    state = frame.inspect()
    step = _require_next(state, action)
    if step.review_sha256 != digest or frame.inspect() != state:
        raise ValueError("Stale recovery review. Inspect the retained evidence again.")
    if action in ("reserve", "retry", "bind"):
        return _prepare(frame, state, action).report
    if action == "extract":
        return _extract(frame, state, on_progress, should_cancel)
    return _close(frame, state, action)
