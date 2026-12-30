"""Fixture-only cooperative worker exclusion and reviewed attempt lifecycle.

One deterministic SQLite gate per reservation store, bound to one journal.
A held write transaction excludes cooperating sessions across processes.
The guard is deliberately coarse (one worker per store); it does not control
external writers, delegated tasks or direct low-level journal/ledger calls.
All cooperating work must stay inside the session until it is quiescent.
Process exit releases the OS lock, not the durable attempt or reservation.
No worker launch, automatic recovery, time-based expiry or production hooks.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
from threading import get_ident
from uuid import uuid4

from .persistent_drive_registry import _schema_rows
from .persistent_job_journal import PersistentJobJournal, JobJournalStore, _identity as _journal_identity
from .persistent_storage_reservations import PersistentStorageReservations, _file_id, _json, _reason, _uuid

_APP_ID = 0x47414D57
_FILENAME = "worker_gate.sqlite3"
_SCHEMA = """
CREATE TABLE gate_identity (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    identity_json TEXT NOT NULL
);
"""


def _dev(value):
    if value is not True:
        raise PermissionError("Explicit development-only worker gate opt-in required.")


@dataclass(frozen=True)
class WorkerGateStore:
    path: Path
    gate_id: str
    file_identity: tuple[int, int]
    journal_store: JobJournalStore
    runtime_scope_sha256: str | None = None


def _identity(store):
    value = [str(store.path), store.gate_id, store.file_identity,
             _journal_identity(store.journal_store)]
    # Preserve the exact historical identity for unscoped fixture gates.
    if store.runtime_scope_sha256 is not None:
        value.append({"runtime_scope_sha256": store.runtime_scope_sha256})
    return _json(value)


def _runtime_scope(runtime_run, journal, reservations):
    if runtime_run is None:
        return None
    from ..core.runtime_run import checked_run
    run = checked_run(runtime_run)
    root = reservations.store.fixture_root
    run.require_directory(root, "gam-manual-review-demo-")
    run.require_directory(reservations.store.path.parent, "gam-reservation-fixture-", parent=root)
    run.require_directory(journal.store.path.parent, "gam-job-fixture-", parent=root)
    return run.digest()


@dataclass(frozen=True)
class AttemptOwnership:
    job_id: str
    reservation_id: str
    attempt_id: str


class WorkerBusyError(RuntimeError):
    """Another cooperating session holds the gate; do not launch or recover."""


class CooperativeWorkerGate:
    def __init__(self):
        raise TypeError("Use explicit create() or open().")

    @staticmethod
    def _validate_services(journal, reservations):
        if (type(journal) is not PersistentJobJournal
                or type(reservations) is not PersistentStorageReservations
                or journal.store.reservation_store != reservations.store):
            raise ValueError("Exact bound job journal and reservation service required.")
        journal.history()
        reservations.history()

    @classmethod
    def create(cls, journal, reservations, *, runtime_run=None, development_mode=False):
        _dev(development_mode)
        cls._validate_services(journal, reservations)
        scope = _runtime_scope(runtime_run, journal, reservations)
        path = reservations.store.path.parent / _FILENAME
        # Never replace or unlink a lock database, including after a crash.
        with path.open("xb"):
            pass
        store = WorkerGateStore(path, str(uuid4()), _file_id(path), journal.store, scope)
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.executescript(_SCHEMA)
            db.execute(f"PRAGMA application_id={_APP_ID}")
            db.execute("PRAGMA user_version=1")
            db.execute("INSERT INTO gate_identity VALUES (1,?)", (_identity(store),))
        return cls.open(store, journal, reservations, development_mode=True, **(
            {} if runtime_run is None else {"runtime_run": runtime_run}))

    @classmethod
    def open(cls, store, journal, reservations, *, runtime_run=None, development_mode=False):
        _dev(development_mode)
        cls._validate_services(journal, reservations)
        if (type(store) is not WorkerGateStore or store.journal_store != journal.store
                or store.path != reservations.store.path.parent / _FILENAME
                or _file_id(store.path) != store.file_identity):
            raise ValueError("Exact worker gate identity and bound journal required.")
        if store.runtime_scope_sha256 != _runtime_scope(runtime_run, journal, reservations):
            raise ValueError("Original independent runtime receipt required for scoped worker gate.")
        _uuid(store.gate_id)
        self = cls.__new__(cls)
        self.store, self._journal, self._reservations = store, journal, reservations
        self._runtime_run = runtime_run
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(_SCHEMA)
            self._schema = _schema_rows(db)
        self._active = None
        with closing(self._connect()) as db:
            self._validate(db)
        return self

    def _check(self):
        if self._runtime_run is not None:
            self._runtime_run.checked_directory()
        if (_file_id(self.store.path) != self.store.file_identity
                or self._journal.store != self.store.journal_store
                or self._reservations.store != self.store.journal_store.reservation_store):
            raise ValueError("Worker gate or bound service identity changed.")

    def _connect(self):
        self._check()
        db = sqlite3.connect(self.store.path.as_uri() + "?mode=rw", uri=True, timeout=0)
        try:
            self._check()
            return db
        except Exception:
            db.close()
            raise

    def _validate(self, db):
        self._check()
        if (db.execute("PRAGMA journal_mode").fetchone() != ("delete",)
                or db.execute("PRAGMA application_id").fetchone() != (_APP_ID,)
                or db.execute("PRAGMA user_version").fetchone() != (1,)
                or _schema_rows(db) != self._schema
                or db.execute("SELECT * FROM gate_identity").fetchall() != [(1, _identity(self.store))]
                or db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]):
            raise ValueError("Worker gate identity, format, schema or integrity mismatch.")

    @contextmanager
    def hold(self):
        """Acquire nonblocking exclusion; never infer writer quiescence from it."""
        with closing(self._connect()) as db:
            try:
                db.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorcode", -1) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise WorkerBusyError("Another cooperating worker holds this gate.") from exc
                raise
            session = None
            try:
                self._validate(db)
                self._journal.history()
                self._reservations.history()
                session = _WorkerSession(self, db)
                self._active = session
                yield session
            finally:
                if session is not None:
                    self._active = None
                db.rollback()


class _WorkerSession:
    """Thread-bound capability valid only while the gate transaction is held."""

    def __init__(self, gate, db):
        self._gate, self._db = gate, db
        self._thread = get_ident()
        self._ownership = None

    def _check(self):
        if (self._gate._active is not self or self._thread != get_ident()
                or not self._db.in_transaction):
            raise RuntimeError("Exact live worker session on its owning thread required.")
        self._gate._check()

    def _idle(self):
        self._check()
        if self._ownership is not None:
            raise RuntimeError("Current attempt must be recorded stopped before another operation.")

    def _job(self, job_id, expected_attempt_id, state):
        self._check()
        if type(job_id) is not str:
            raise ValueError("Exact job identity required.")
        if expected_attempt_id is not None:
            _uuid(expected_attempt_id)
        job = next((j for j in self._gate._journal.jobs if j.demand.job_id == job_id), None)
        if job is None or job.state != state or job.attempt_id != expected_attempt_id:
            raise ValueError("Exact current job state and attempt identity required.")
        return job

    def _transition(self, job_id, action, *, reason, writes_stopped=False, **kwargs):
        journal = self._gate._journal
        plan = journal.preview_transition(job_id, action, reason=reason, **kwargs)
        return journal.confirm(plan, confirmed=True, writes_stopped=writes_stopped)

    def start(self, job_id, *, reason, confirmed=False):
        """Commit start intent before handing the exact attempt to a caller."""
        self._idle()
        if confirmed is not True:
            raise PermissionError("Explicit attempt start confirmation required.")
        self._job(job_id, None, "reserved")
        if any(job.state == "started" for job in self._gate._journal.jobs):
            raise ValueError("Unresolved historical attempt; reconcile before starting another job.")
        result = self._transition(job_id, "start", reason=reason)
        job = result.saved.record
        self._ownership = AttemptOwnership(job_id, job.reservation_id, job.attempt_id)
        return self._ownership

    def start_reviewed(self, reviewed, job_id, *, reason, confirmed=False):
        """Admit one reviewed FIFO candidate without releasing the exclusive gate.

        This remains single-worker admission; a second engine cannot enter.
        The advisory plan is rechecked before committing the start intent.
        """
        from .dual_engine_planner import SchedulingPlan, plan_dual_engine

        self._idle()
        if confirmed is not True:
            raise PermissionError("Explicit attempt start confirmation required.")
        if type(reviewed) is not SchedulingPlan or type(job_id) is not str:
            raise ValueError("Exact reviewed scheduling plan and job identity required.")
        current = plan_dual_engine(self._gate._journal, development_mode=True)
        if current != reviewed or not current.proposed:
            raise ValueError("Scheduling plan changed or has no eligible candidates.")
        if current.proposed[0].job.demand.job_id != job_id:
            raise ValueError("First proposed FIFO candidate required.")
        return self.start(job_id, reason=reason, confirmed=True)

    def start_engine_reviewed(self, reviewed, job_id, *, kind, reason, confirmed=False):
        """Bind reviewed admission to the requested engine before any write.

        This is an engine-specific admission boundary, not a second lifetime
        lock. The existing exclusive session and FIFO policy remain mandatory.
        """
        self._idle()
        if confirmed is not True:
            raise PermissionError("Explicit attempt start confirmation required.")
        if type(kind) is not str or kind not in ("download", "extract"):
            raise ValueError("Exact worker engine kind required.")
        job = self._job(job_id, None, "reserved")
        if job.kind != kind:
            raise ValueError("Reserved job belongs to a different worker engine.")
        return self.start_reviewed(reviewed, job_id, reason=reason, confirmed=True)

    def verify_ownership(self, ownership):
        """Return the current started job for this exact live capability.

        Read-only evidence, not permission for external or parallel writers.
        The result is valid only at the time of this cooperating session check.
        """
        self._check()
        if type(ownership) is not AttemptOwnership or ownership is not self._ownership:
            raise ValueError("Exact attempt ownership from this session required.")
        job = self._job(ownership.job_id, ownership.attempt_id, "started")
        if job.reservation_id != ownership.reservation_id:
            raise ValueError("Attempt reservation changed.")
        claims = tuple(claim for claim in self._gate._reservations.outstanding
                       if claim.reservation_id == ownership.reservation_id)
        if len(claims) != 1 or claims[0].demand != job.demand:
            raise ValueError("Exact outstanding reservation required for ownership.")
        if self._job(ownership.job_id, ownership.attempt_id, "started") != job:
            raise ValueError("Owned job changed during verification.")
        return job

    def verify_engine_ownership(self, ownership, *, kind):
        """Return exact engine and logical volume evidence for a live attempt.

        This is read-only, thread-bound evidence under the existing exclusive
        gate, not an independent lifetime lock or permission to dispatch.
        Zero-byte input roles remain part of the conflict footprint.
        """
        from .dual_engine_planner import _volumes

        if type(kind) is not str or kind not in ("download", "extract"):
            raise ValueError("Exact worker engine kind required.")
        job = self.verify_ownership(ownership)
        if job.kind != kind:
            raise ValueError("Attempt belongs to a different worker engine.")
        return job, _volumes(job.demand)

    def review_disjoint_candidate(self, ownership, *, kind, candidate_id):
        """Return read-only candidate evidence, never concurrent admission.

        Only the exact live attempt may account for an unresolved blocker.
        The opposite engine's FIFO head must have an exact reserved claim
        and a disjoint logical footprint, including zero-byte input roles.
        """
        from .dual_engine_planner import plan_dual_engine

        active, volumes = self.verify_engine_ownership(ownership, kind=kind)
        if type(candidate_id) is not str:
            raise ValueError("Exact candidate identity required.")
        plan = plan_dual_engine(self._gate._journal, development_mode=True)
        if plan.blockers != (f"unresolved_attempt:{active.demand.job_id}",):
            raise ValueError("Unresolved scheduling evidence; reconcile first.")
        other = "extract" if kind == "download" else "download"
        head = next((row for row in plan.rows if row.job.kind == other
                     and row.job.state in ("queued", "reserved")), None)
        if (head is None or head.job.demand.job_id != candidate_id
                or head.job.state != "reserved" or head.claim is None):
            raise ValueError("Exact reserved opposite-engine FIFO head required.")
        if set(volumes).intersection(head.volumes):
            raise ValueError("Candidate shares a logical volume with the live attempt.")
        if self.verify_engine_ownership(ownership, kind=kind) != (active, volumes):
            raise ValueError("Live ownership evidence changed.")
        # Ownership alone does not prove the opposite queue or claims stayed
        # unchanged while reviewing. Compare the entire advisory snapshot.
        if plan_dual_engine(self._gate._journal, development_mode=True) != plan:
            raise ValueError("Candidate scheduling evidence changed; review again.")
        return head

    def stop(self, ownership, *, outcome, reason, writes_stopped=False, confirmed=False):
        self._check()
        if writes_stopped is not True or confirmed is not True:
            raise PermissionError("Explicit stopped-write attestation and confirmation required.")
        if type(ownership) is not AttemptOwnership or ownership is not self._ownership:
            raise ValueError("Exact attempt ownership from this session required.")
        job = self._job(ownership.job_id, ownership.attempt_id, "started")
        if job.reservation_id != ownership.reservation_id:
            raise ValueError("Attempt reservation changed.")
        result = self._transition(ownership.job_id, "stop", reason=reason,
                                  outcome=outcome, writes_stopped=True)
        self._ownership = None
        return result

    def recover_interrupted(self, job_id, attempt_id, *, reason,
                            writes_stopped=False, confirmed=False):
        """Review a prior attempt only after independent quiescence evidence."""
        self._idle()
        if writes_stopped is not True or confirmed is not True:
            raise PermissionError("Independent stopped-write attestation and confirmation required.")
        _uuid(attempt_id)
        self._job(job_id, attempt_id, "started")
        return self._transition(job_id, "stop", reason=reason,
                                outcome="interrupted", writes_stopped=True)

    def release_stopped(self, job_id, attempt_id, *, reason,
                        writes_stopped=False, confirmed=False):
        """Release only the exact stopped claim; acknowledgement is separate.

        A fresh stopped-write attestation is still mandatory. Holding the
        gate excludes cooperating sessions, not unrelated filesystem writers.
        """
        self._idle()
        if writes_stopped is not True or confirmed is not True:
            raise PermissionError("Independent stopped-write attestation and confirmation required.")
        job = self._job(job_id, attempt_id, "stopped")
        ledger = self._gate._reservations
        preview = ledger.preview_release(job.reservation_id, reason=_reason(
            f"Cooperative gate {self._gate.store.gate_id}, job {job_id}, "
            f"attempt {attempt_id}: {_reason(reason)}"))
        if preview.reservation.demand != job.demand:
            raise ValueError("Exact stopped job reservation budgets required.")
        # Re-read the job before mutating the separate ledger. Cooperating
        # callers keep the gate held; noncooperating callers are out of scope.
        if self._job(job_id, attempt_id, "stopped") != job:
            raise ValueError("Stopped job changed; review again.")
        return ledger.confirm_release(preview, writes_stopped=True, confirmed=True)

    def acknowledge_release(self, job_id, attempt_id, *, reason, confirmed=False):
        """Recover the safe release/acknowledgement gap without another release."""
        self._idle()
        if confirmed is not True:
            raise PermissionError("Explicit release acknowledgement required.")
        self._job(job_id, attempt_id, "stopped")
        return self._transition(job_id, "ack_release", reason=reason)
