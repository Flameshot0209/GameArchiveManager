"""Durable, generated-only native extraction inspection across process lifetimes.

A ticket records the exact original source and store identities before admission.
The separately retained digest is required to reopen it. No reconstruction of a
live browser handoff or production path authority. Recovery actions must be
separately reviewed and confirmed in a new, exclusive fixture session.
A separately confirmed acknowledgement can close an already-released, verified
completed attempt; it cannot free capacity, resume work, or repair files.
The digest is cooperative evidence, not a signature against hostile writers.
"""
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
import sqlite3
from pathlib import Path
from tempfile import gettempdir

from ..core.runtime_run import (RuntimeFixtureRun, checked_run, recovery_workload_admission,
                                recovery_workload_gate)
from .cooperative_worker_gate import AttemptOwnership, CooperativeWorkerGate, WorkerGateStore
from .decision_journal import DecisionJournal
from .extraction_recovery import _folder, _inspect_held, ExtractionInspection
from .fixture_acquisition_plan import PlannedMember
from .native_extraction_source import NativeFixtureExtractionHandoff, NativeFixtureExtractionSource
from .native_recovery_actions import RecoveryStep, propose_step, apply_step
from .persistent_drive_registry import _ordinary_path
from .persistent_job_journal import JobJournalStore, PersistentJobJournal, JobRecord, _claim_events
from .persistent_storage_reservations import ReservationStore, PersistentStorageReservations, _json, _uuid
from .synthetic_finalization import _read_regular, _write_exclusive
from .synthetic_transfer import _dir_id
from .zip_fixture import MAX_ARCHIVE_BYTES, review_zip_fixture

_DEV = {"development_mode": True}
_LIMIT = 65536
_SCOPE = "generated-managed-review-demo"
_PREFIX = "native-recovery-"


@dataclass(frozen=True)
class NativeRecoveryTicket:
    path: Path
    sha256: str


@dataclass(frozen=True)
class NativeRecoveryEvidence:
    """Historical observations and optional, separately confirmed recovery steps."""
    job: JobRecord
    claim_status: str
    inspection: ExtractionInspection | None
    job_revision: int
    reservation_revision: int
    acknowledgement_review_sha256: str | None = None
    next_step: RecoveryStep | None = None
    recovery_note: str | None = None


def _digest(data):
    return sha256(data).hexdigest()


def _canonical(value):
    return _json(value).encode("utf-8")


def _check_digest(value):
    if type(value) is not str or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError("Exact lowercase SHA-256 required.")
    return value


def _identity(value):
    if (type(value) is not list or len(value) != 2
            or any(type(v) is not int or v < 0 for v in value) or not value[1]):
        raise ValueError("Exact fixture identity required.")
    return tuple(value)


def _named_dir(path, prefix, parent):
    if path.parent != parent or not path.name.startswith(prefix) or path.name == prefix:
        raise ValueError("Expected exact generated fixture directory.")
    return _ordinary_path(path)


def _root_for_ticket(path, runtime_run=None):
    parent = path.parent.parent.parent
    if runtime_run is None:
        temp = Path(gettempdir()).resolve(strict=True)
        if not parent.is_relative_to(temp):
            raise ValueError("Recovery ticket must remain under the temporary fixture area.")
    else:
        if checked_run(runtime_run).checked_directory() != parent:
            raise ValueError("Recovery ticket must remain in the original generated runtime run.")
        runtime_run.require_directory(path.parent.parent, "gam-manual-review-demo-")
        runtime_run.require_directory(path.parent, "gam-reservation-fixture-", parent=path.parent.parent)
    _ordinary_path(parent)
    root = _named_dir(path.parent.parent, "gam-manual-review-demo-", parent)
    _named_dir(path.parent, "gam-reservation-fixture-", root)
    if not path.name.startswith(_PREFIX) or not path.name.endswith(".json"):
        raise ValueError("Expected generated recovery ticket name.")
    _uuid(path.name[len(_PREFIX):-5])
    return root


def _descriptor(store, id_name):
    return {"path": str(store.path), "id": getattr(store, id_name), "identity": store.file_identity}


def _ticket_material(gate, handoff, *, capacity_profile=None, development_mode=False):
    """Derive exact canonical ticket data from the original queued handoff."""
    if development_mode is not True:
        raise PermissionError("Explicit generated-only recovery ticket opt-in required.")
    if (type(gate) is not CooperativeWorkerGate or type(handoff) is not NativeFixtureExtractionHandoff
            or gate._active is None or gate._journal is not handoff._journal):
        raise ValueError("Exact native handoff and held worker gate required.")
    gate._active._check()
    source, _ = handoff.read_for_gate(gate)
    if handoff._observation().job.state != "queued":
        raise ValueError("Recovery ticket must precede admission.")
    reservations = gate._reservations.store
    path = reservations.path.parent / (_PREFIX + source.flag_id + ".json")
    runtime_run = handoff._runtime_run
    if gate._runtime_run is not runtime_run:
        raise ValueError("Original runtime-scoped native worker gate required.")
    root = _root_for_ticket(path, runtime_run)
    if reservations.scope != _SCOPE or reservations.fixture_root != root:
        raise ValueError("Exact generated managed demo reservation scope required.")
    value = {"version": 1, "source": asdict(source), "flag_sha256": _digest(_canonical(asdict(handoff._flag))),
             "decision": {"path": str(handoff._decision.path), "id": handoff._decision.store_id},
             "directory": str(handoff._directory),
             "reservation": {**_descriptor(reservations, "store_id"), "floor": reservations.safety_floor_bytes},
             "journal": _descriptor(gate._journal.store, "journal_id"),
             "gate": _descriptor(gate.store, "gate_id")}
    if capacity_profile is not None:
        value.update(version=2, capacity_profile=_check_digest(capacity_profile))
    if runtime_run is not None:
        scope = runtime_run.digest()
        if capacity_profile is None or gate.store.runtime_scope_sha256 != scope:
            raise ValueError("Exact scoped gate and reviewed generated capacity profile required.")
        value.update(version=3, runtime_scope_sha256=scope)
    data = _canonical(value)
    if len(data) > _LIMIT:
        raise ValueError("Generated recovery ticket exceeds bounds.")
    return path, data


def seal_native_recovery_ticket(gate, handoff, *, capacity_profile=None, development_mode=False):
    """Explicit pre-admission preparation under the existing held gate."""
    path, data = _ticket_material(gate, handoff, capacity_profile=capacity_profile,
                                  development_mode=development_mode)
    try:
        _write_exclusive(path, data)
    except FileExistsError:
        # An exact deferral may have already created this ticket. Never replace a
        # conflicting, incomplete or linked ticket.
        if _read_regular(path, _LIMIT)[1] != data:
            raise ValueError("Conflicting existing recovery ticket; admission blocked.")
    return NativeRecoveryTicket(path, _digest(data))


def validate_prepared_native_recovery_ticket(gate, handoff, ticket, *, expected_identity=None,
                                              capacity_profile=None, development_mode=False):
    """Revalidate the exact previously prepared ticket; never create or repair it."""
    path, data = _ticket_material(gate, handoff, capacity_profile=capacity_profile,
                                  development_mode=development_mode)
    if type(ticket) is not NativeRecoveryTicket or ticket != NativeRecoveryTicket(path, _digest(data)):
        raise ValueError("Exact prepared native recovery locator required.")
    identity, current = _read_regular(path, _LIMIT, expected_identity)
    if current != data:
        raise ValueError("Prepared native recovery ticket changed; admission blocked.")
    return identity


def _load(ticket, runtime_run=None):
    if type(ticket) is not NativeRecoveryTicket or not isinstance(ticket.path, Path):
        raise ValueError("Exact generated recovery ticket required.")
    expected = _check_digest(ticket.sha256)
    root = _root_for_ticket(ticket.path, runtime_run)
    identity, data = _read_regular(ticket.path, _LIMIT)
    if _digest(data) != expected:
        raise ValueError("Recovery ticket digest mismatch.")
    value = json.loads(data)
    keys = {"version", "source", "flag_sha256", "decision", "directory", "reservation", "journal", "gate"}
    versions = (1, 2) if runtime_run is None else (3,)
    if type(value) is not dict or type(value.get("version")) is not int or value["version"] not in versions:
        raise ValueError("Unsupported generated recovery ticket or missing independent runtime receipt.")
    if value["version"] in (2, 3):
        keys.add("capacity_profile")
        _check_digest(value.get("capacity_profile"))
    if value["version"] == 3:
        keys.add("runtime_scope_sha256")
        if value.get("runtime_scope_sha256") != runtime_run.digest():
            raise ValueError("Original independent runtime receipt differs from extraction ticket.")
    if set(value) != keys or _canonical(value) != data:
        raise ValueError("Invalid canonical recovery ticket.")
    return root, identity, data, value


def _source(value):
    raw = dict(value)
    for name in ("directory_identity", "output_identity"):
        raw[name] = _identity(raw[name])
    source = NativeFixtureExtractionSource(**raw)
    if type(source.archive_bytes) is not int or not 0 < source.archive_bytes <= MAX_ARCHIVE_BYTES:
        raise ValueError("Invalid generated source byte bound.")
    _check_digest(source.archive_sha256)
    _uuid(source.flag_id)
    return source


def _services(root, ticket, value, source, runtime_run=None):
    """Validate all paths and scopes before opening any of the stores."""
    temp = root.parent
    decision = value["decision"]
    dp = Path(decision["path"])
    _named_dir(dp.parent, "gam-decision-fixture-", temp)
    if dp.name != "decision_journal.sqlite3" or decision["id"] != source.decision_store_id:
        raise ValueError("Foreign decision sidecar.")
    directory = _named_dir(Path(value["directory"]), "gam-native-browser-fixture-", temp)
    if _dir_id(directory) != source.directory_identity:
        raise ValueError("Native source directory changed.")
    r, j, g = (value[k] for k in ("reservation", "journal", "gate"))
    rp, jp, gp = (Path(v["path"]) for v in (r, j, g))
    _named_dir(jp.parent, "gam-job-fixture-", root)
    if runtime_run is not None:
        runtime_run.require_directory(dp.parent, "gam-decision-fixture-")
        runtime_run.require_directory(directory, "gam-native-browser-fixture-")
        runtime_run.require_directory(jp.parent, "gam-job-fixture-", parent=root)
    if (rp != ticket.path.parent / "reservations.sqlite3"
            or gp != ticket.path.parent / "worker_gate.sqlite3" or jp.name != "jobs.sqlite3"
            or r["id"] != source.reservation_store_id or j["id"] != source.queue_journal_id):
        raise ValueError("Foreign generated recovery stores.")
    rs = ReservationStore(rp, _uuid(r["id"]), _SCOPE, root, _identity(r["identity"]), r["floor"])
    js = JobJournalStore(jp, _uuid(j["id"]), _identity(j["identity"]), rs)
    gs = WorkerGateStore(gp, _uuid(g["id"]), _identity(g["identity"]), js,
                         value.get("runtime_scope_sha256"))
    return dp, directory, rs, js, gs


class _RestartSource:
    """Re-verify the retained source without recreating a live Qt request."""
    def __init__(self, source, directory, flag_sha, decision, journal, runtime_run=None):
        self.source, self.directory = source, directory
        self.flag_sha, self.decision, self.journal = _check_digest(flag_sha), decision, journal
        self._runtime_run = runtime_run

    def observation(self):
        if self._runtime_run is not None:
            self._runtime_run.checked_directory()
        state = self.decision.snapshot(**_DEV)
        flag = next((f for f in state.flags if f.flag_id == self.source.flag_id), None)
        if flag is None or _digest(_canonical(asdict(flag))) != self.flag_sha:
            raise ValueError("Original verified decision flag changed.")
        observation = self.decision.inspect_fixture_queue(flag.flag_id, self.journal, **_DEV)
        if (observation.decision_revision != state.revision or observation.status != "acknowledged"
                or observation.binding != flag.queue_binding or observation.job is None
                or observation.job.kind != "extract" or observation.job.demand != flag.extraction_intent.demand):
            raise ValueError("Original acknowledged extraction queue changed.")
        source, transfer, binding, receipt = self.source, flag.transfer, flag.queue_binding, flag.queue_receipt
        if (transfer is None or transfer.stream is None or receipt is None or binding is None
                or transfer.stream.last_signal is None or transfer.stream.last_signal.action != "complete"
                or transfer.planned_intent != flag.extraction_intent
                or source.decision_store_id != self.decision.store_id
                or (source.game_id, source.version_id) != (flag.context.game_id, flag.context.version_id)
                or (source.source_id, source.source_revision) != (flag.context.source_id, flag.context.source_revision)
                or (source.session_id, source.transfer_id) != (flag.session_id, transfer.transfer_id)
                or (source.candidate_id, source.stream_id) != (transfer.candidate_id, transfer.stream.identity.stream_id)
                or type(source.native_request_id) is not int or type(source.source_revision) is not int
                or type(source.queue_revision) is not int
                or source.queue_identity_sha256 != binding.identity_sha256
                or (source.queue_revision, source.queue_event_sha256) != (receipt.queue_revision, receipt.event_sha256)
                or (source.input_volume_id, source.destination_volume_id) != (
                    flag.extraction_intent.staging_volume_id, flag.extraction_intent.destination_volume_id)):
            raise ValueError("Saved source differs from the verified transfer or queue receipt.")
        return observation, flag

    @property
    def demand(self):
        return self.observation()[0].job.demand

    def read_for_gate(self, gate):
        if (gate._journal is not self.journal or gate._active is None
                or gate._runtime_run is not self._runtime_run):
            raise ValueError("Exact recovery journal and worker exclusion required.")
        gate._active._check()
        return self.read()

    def read(self):
        before, flag = self.observation()
        source = self.source
        path = self.directory / "generated-fixture.zip"
        if _dir_id(self.directory) != source.directory_identity:
            raise ValueError("Native source directory changed.")
        identity, data = _read_regular(path, source.archive_bytes, source.output_identity)
        if (len(data) != source.archive_bytes or _digest(data) != source.archive_sha256
                or _read_regular(path, source.archive_bytes, identity)[1] != data
                or _dir_id(self.directory) != source.directory_identity or self.observation() != (before, flag)):
            raise ValueError("Original native source or queue changed.")
        archive = review_zip_fixture(data, **_DEV)
        intent = flag.extraction_intent
        if (intent.archive_sha256 != source.archive_sha256 or intent.archive_bytes != source.archive_bytes
                or tuple(PlannedMember(m.name, m.byte_count, m.sha256) for m in archive.members) != intent.members):
            raise ValueError("Original verified extraction intent changed.")
        return source, data


def _claim_status(job, jobs, ledger, outstanding):
    claims = tuple(c for c in outstanding if c.demand.job_id == job.demand.job_id)
    if job.reservation_id is None:
        return ("none outstanding" if not claims else
                "unbound outstanding claim" if len(claims) == 1 and claims[0].demand == job.demand
                else "conflicting outstanding claims")
    events = _claim_events(ledger, job.demand, job.reservation_id)
    if events[0].action != "admit" or events[0].revision != job.admission_revision:
        raise ValueError("Exact historical claim admission required.")
    if events[-1].action == "admit" and claims == (events[0].reservation,):
        return "matching outstanding claim"
    if events[-1].action == "release" and not claims:
        # A valid output seal cannot establish the order of two stores.
        # As in live settlement, the release must be newer than the
        # reservation snapshot at the exact attempt's durable stop.
        stops = [e for e in jobs if e.action == "stop"
                 and e.record.reservation_id == job.reservation_id
                 and e.record.attempt_id == job.attempt_id]
        if len(stops) != 1 or events[-1].revision <= stops[0].ledger_revision:
            return "conflicting recorded release"
        if job.state == "finished" and job.release_revision == events[-1].revision:
            return "recorded release acknowledged"
        if job.state == "stopped" and job.release_revision is None:
            return "recorded release, acknowledgement pending"
        return "conflicting recorded release"
    return "conflicting claim evidence"


def _ack_review(ticket, identity, job, claim, inspection, observation, jobs, ledger):
    if (job.state != "stopped" or job.outcome != "completed"
            or claim != "recorded release, acknowledgement pending"
            or inspection is None or inspection.status != "validated_complete"):
        return None
    # Bind the exact retained locator and both complete, append-only histories,
    # not merely the visible job or a pair of revision counters. The stop seal
    # in the history binds the freshly validated output identities and bytes.
    return _digest(_canonical({
        "purpose": "generated-restart-acknowledgement-v1",
        "ticket": str(ticket.path), "ticket_sha256": ticket.sha256,
        "ticket_identity": identity, "decision_revision": observation.decision_revision,
        "job_id": job.demand.job_id, "attempt_id": job.attempt_id,
        "jobs": [asdict(e) for e in jobs], "ledger": [asdict(e) for e in ledger],
    }))


@dataclass(frozen=True)
class _Evidence:
    actual: tuple
    observation: object
    jobs: tuple
    ledger: tuple
    outstanding: tuple
    report: NativeRecoveryEvidence


@dataclass(frozen=True)
class _RecoverySession:
    ticket: NativeRecoveryTicket
    identity: tuple
    data: bytes
    capacity_profile: str | None
    verifier: _RestartSource
    gate: CooperativeWorkerGate
    held: object

    def check_ticket(self):
        self.held._check()
        if _read_regular(self.ticket.path, _LIMIT, self.identity)[1] != self.data:
            raise ValueError("Recovery ticket changed during the operation.")

    def inspect(self):
        self.check_ticket()
        actual = self.verifier.read()
        observation, _ = self.verifier.observation()
        job = observation.job
        journal, reservations = self.gate._journal, self.gate._reservations
        jobs, ledger = journal._evidence()
        outstanding = reservations.outstanding
        if observation.job_revision != len(jobs):
            raise ValueError("Job evidence changed during restart inspection.")
        claim = _claim_status(job, jobs, ledger, outstanding)
        inspection = None
        if job.attempt_id is not None:
            owner = AttemptOwnership(job.demand.job_id, job.reservation_id, job.attempt_id)
            archive = review_zip_fixture(actual[1], **_DEV)
            inspection = _inspect_held(self.gate, self.held, owner, actual[1], archive,
                                       _folder(self.gate, owner), self.verifier,
                                       read_source=lambda held, reader: reader.read_for_gate(held._gate))
        if (self.verifier.read() != actual or self.verifier.observation()[0] != observation
                or journal._evidence() != (jobs, ledger) or reservations.outstanding != outstanding):
            raise ValueError("Restart evidence changed; no disposition issued.")
        self.check_ticket()
        ack = _ack_review(self.ticket, self.identity, job, claim, inspection, observation, jobs, ledger)
        report = NativeRecoveryEvidence(job, claim, inspection, len(jobs), len(ledger), ack)
        evidence = _Evidence(actual, observation, jobs, ledger, outstanding, report)
        step, note = propose_step(self, evidence)
        # Conflicting historical evidence also disarms a legacy completion acknowledgement.
        return replace(evidence, report=replace(report, next_step=step, recovery_note=note,
                       acknowledgement_review_sha256=ack if note is None else None))

    def acknowledge(self, before, review_sha256):
        job = before.report.job
        if review_sha256 != before.report.acknowledgement_review_sha256 or review_sha256 is None:
            raise ValueError("Exact eligible acknowledgement review changed or unavailable; inspect again.")
        self.held._idle()
        journal = self.gate._journal
        plan = journal.preview_transition(job.demand.job_id, "ack_release",
            reason="Explicit generated restart acknowledgement of verified completed attempt")
        release = _claim_events(before.ledger, job.demand, job.reservation_id)[-1].revision
        if (plan.previous_history != before.jobs or plan.reservation_history != before.ledger
                or plan.event.record != replace(job, state="finished", release_revision=release)
                or self.inspect() != before):
            raise ValueError("Acknowledgement evidence changed; inspect again.")
        result = journal.confirm(plan, confirmed=True)
        after = self.inspect()
        if (after.jobs != (*before.jobs, result.saved) or after.ledger != before.ledger
                or after.outstanding != before.outstanding or result.saved != plan.event
                or after.report.inspection != before.report.inspection):
            raise ValueError("Acknowledgement response uncertain; inspect retained evidence again.")
        return after.report


@contextmanager
def _open_ticket(ticket, runtime_run=None):
    root, identity, data, value = _load(ticket, runtime_run)
    source = _source(value["source"])
    if ticket.path.name != _PREFIX + source.flag_id + ".json":
        raise ValueError("Recovery ticket flag mismatch.")
    dp, directory, rs, js, gs = _services(root, ticket, value, source, runtime_run)
    decision = DecisionJournal.reopen(dp, source.decision_store_id, **_DEV)
    reservations = PersistentStorageReservations.open(rs, _SCOPE, **_DEV)
    try:
        journal = PersistentJobJournal.open(js, reservations, **_DEV)
        try:
            gate = CooperativeWorkerGate.open(gs, journal, reservations, **_DEV, **(
                {} if runtime_run is None else {"runtime_run": runtime_run}))
            verifier = _RestartSource(source, directory, value["flag_sha256"], decision, journal, runtime_run)
            with gate.hold() as session:
                yield _RecoverySession(ticket, identity, data, value.get("capacity_profile"),
                                       verifier, gate, session)
        finally:
            journal.close()
    finally:
        reservations.close()


def inspect_native_restart(ticket, *, runtime_run=None, development_mode=False, resource_gate=None):
    """Observe one ticket under exclusion; never change either history."""
    if development_mode is not True:
        raise PermissionError("Explicit generated-only restart inspection required.")
    with recovery_workload_admission(runtime_run, resource_gate, development_mode=development_mode):
        with _open_ticket(ticket, runtime_run) as recovery:
            return recovery.inspect().report


def acknowledge_native_restart_release(ticket, review_sha256, *, confirmed=False,
                                       writes_stopped=False, runtime_run=None, development_mode=False, resource_gate=None):
    """Append only the acknowledgement of an already-released completed job."""
    if development_mode is not True or confirmed is not True or writes_stopped is not True:
        raise PermissionError("Generated-only scope, independent stopped-write attestation and explicit confirmation required.")
    digest = _check_digest(review_sha256)
    with recovery_workload_admission(runtime_run, resource_gate, development_mode=development_mode):
        with _open_ticket(ticket, runtime_run) as recovery:
            return recovery.acknowledge(recovery.inspect(), digest)


def confirm_native_recovery_step(ticket, action, review_sha256, *, confirmed=False,
                                 writes_stopped=False, capacity_authorized=False,
                                 runtime_run=None, development_mode=False, on_progress=None, should_cancel=None, resource_gate=None):
    """Apply a single explicitly reviewed action using a newly verified snapshot."""
    if development_mode is not True or confirmed is not True or writes_stopped is not True:
        raise PermissionError("Generated scope, explicit confirmation and stopped-write attestation required.")
    digest = _check_digest(review_sha256)
    with recovery_workload_admission(runtime_run, resource_gate, development_mode=development_mode):
        with _open_ticket(ticket, runtime_run) as recovery:
            return apply_step(recovery, action, digest, capacity_authorized=capacity_authorized,
                              on_progress=on_progress, should_cancel=should_cancel)


def _interactive_extraction():
    """Optional parent pipe for progress and cooperative cancellation only."""
    import os
    import sys
    from threading import Event, Thread
    requested = Event()

    def watch():
        try:
            # One byte or a disconnected parent requests a safe stop. Use
            # an unbuffered read so no buffered stdin lock survives shutdown.
            os.read(sys.stdin.fileno(), 1)
        except (OSError, ValueError, AttributeError):
            pass
        requested.set()

    def progress(item):
        print("GAM-PROGRESS " + _json(asdict(item)), file=sys.stderr, flush=True)

    Thread(target=watch, name="gam-recovery-cancel", daemon=True).start()
    return {"on_progress": progress, "should_cancel": lambda item: requested.is_set()}


def main():
    """Explicit generated inspection, acknowledgement or one reviewed step."""
    import argparse
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--development-mode", action="store_true", required=True)
    parser.add_argument("--ticket", type=Path, required=True)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--runtime-receipt", help="Independent exact generated runtime run receipt")
    parser.add_argument("--workload-receipt", help="Independent original workload gate receipt for a bound run")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--acknowledge-release", action="store_true")
    action.add_argument("--confirm-recovery")
    parser.add_argument("--authorize-fixture-capacity", action="store_true")
    parser.add_argument("--interactive-extraction", action="store_true")
    parser.add_argument("--review-sha256")
    parser.add_argument("--writes-stopped", action="store_true")
    args = parser.parse_args()
    try:
        ticket = NativeRecoveryTicket(args.ticket, args.sha256)
        runtime_run = (None if args.runtime_receipt is None else
                       RuntimeFixtureRun.reopen(args.runtime_receipt, development_mode=args.development_mode))
        resource_gate = recovery_workload_gate(runtime_run, args.workload_receipt)
        if args.interactive_extraction and args.confirm_recovery != "extract":
            raise ValueError("Progress is available only for an explicit generated extraction.")
        if args.confirm_recovery is not None:
            report = confirm_native_recovery_step(ticket, args.confirm_recovery, args.review_sha256,
                confirmed=True, writes_stopped=args.writes_stopped, development_mode=args.development_mode,
                capacity_authorized=args.authorize_fixture_capacity, runtime_run=runtime_run, resource_gate=resource_gate,
                **(_interactive_extraction() if args.interactive_extraction else {}))
        elif args.authorize_fixture_capacity:
            raise ValueError("Capacity authorization requires an applicable recovery step.")
        elif args.acknowledge_release:
            report = acknowledge_native_restart_release(ticket, args.review_sha256,
                confirmed=True, writes_stopped=args.writes_stopped, development_mode=args.development_mode,
                runtime_run=runtime_run, resource_gate=resource_gate)
        else:
            if args.review_sha256 is not None or args.writes_stopped:
                raise ValueError("Select an explicit recovery or acknowledgement action.")
            report = inspect_native_restart(ticket, runtime_run=runtime_run, development_mode=args.development_mode,
                                            resource_gate=resource_gate)
    except (ValueError, OSError, RuntimeError, PermissionError, TypeError, KeyError, RecursionError, sqlite3.Error) as exc:
        parser.exit(2, f"Restart evidence refused: {exc}\n")
    print(json.dumps(asdict(report), default=str, sort_keys=True))


if __name__ == "__main__":
    main()
