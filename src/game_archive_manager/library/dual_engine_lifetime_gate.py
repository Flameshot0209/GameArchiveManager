"""Development-only independent engine lifetimes and serialized admission.

The legacy exclusive worker gate and this protocol share the same deterministic
primary filename. No migration, mixed-protocol opening or dispatch is supported.
The primary database serializes brief admission decisions; distinct engine
databases hold nonblocking lifetime locks. A lease proves a cooperating lock,
NOT a started job, quiescence, capacity, or authorization to write an archive.
Reviewed synthetic attempts can coexist only when the same gate handle has
exact live opposite-engine ownership and disjoint logical volume evidence.
Process exit releases SQLite locks but cannot reconcile durable attempts.
"""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
import sqlite3
from threading import RLock, get_ident
from uuid import uuid4

from .cooperative_worker_gate import AttemptOwnership, CooperativeWorkerGate, WorkerBusyError
from .persistent_drive_registry import _schema_rows
from .persistent_job_journal import JobJournalStore, _identity as _journal_identity
from .persistent_storage_reservations import _file_id, _json, _reason, _uuid

_APP_ID = 0x47414D57
_VERSION = 2
_ROLES = ("admission", "download", "extract")
_NAMES = ("worker_gate.sqlite3", "worker_gate.download.sqlite3",
          "worker_gate.extract.sqlite3")
_SCHEMA = """
CREATE TABLE gate_identity (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    identity_json TEXT NOT NULL
);
"""


def _dev(value):
    if value is not True:
        raise PermissionError("Explicit development-only dual engine gate opt-in required.")


def _kind(kind):
    if type(kind) is not str or kind not in _ROLES[1:]:
        raise ValueError("Exact worker engine kind required.")
    return kind


@dataclass(frozen=True)
class EngineLockStore:
    role: str
    path: Path
    file_identity: tuple[int, int]


@dataclass(frozen=True)
class DualEngineGateStore:
    gate_id: str
    journal_store: JobJournalStore
    locks: tuple[EngineLockStore, ...]
    max_live_attempts: int = 2


def _attempt_limit(value):
    if type(value) is not int or value not in (1, 2):
        raise ValueError("Generated gate requires an explicit one- or two-attempt limit.")
    return value


def _identity(store, role):
    value = [_VERSION, store.gate_id, _journal_identity(store.journal_store),
             [[lock.role, str(lock.path), lock.file_identity]
              for lock in store.locks], role]
    # Default retains the exact original v2 identity. The conservative
    # extension is distinct, so an old/default descriptor cannot open it.
    if _attempt_limit(store.max_live_attempts) == 1:
        value.append({"max_live_attempts": 1})
    return _json(value)


class DualEngineLifetimeGate:
    """Independent cooperating lifetimes and serialized synthetic attempts."""

    def __init__(self):
        raise TypeError("Use explicit create() or open().")

    @classmethod
    def create(cls, journal, reservations, *, development_mode=False, max_live_attempts=2):
        _dev(development_mode)
        _attempt_limit(max_live_attempts)
        CooperativeWorkerGate._validate_services(journal, reservations)
        root = reservations.store.path.parent
        paths = tuple(root / name for name in _NAMES)
        # Preflight all names; create the legacy-conflicting primary first.
        # Never remove any partial lock set on failure: fail closed and leave
        # evidence for explicit reconciliation instead of replacing locks.
        if any(path.exists() or path.is_symlink() for path in paths):
            raise FileExistsError("Worker gate lock set already exists.")
        locks = []
        for role, path in zip(_ROLES, paths, strict=True):
            with path.open("xb"):
                pass
            locks.append(EngineLockStore(role, path, _file_id(path)))
        store = DualEngineGateStore(str(uuid4()), journal.store, tuple(locks), max_live_attempts)
        for lock in store.locks:
            with closing(sqlite3.connect(lock.path.as_uri() + "?mode=rw", uri=True)) as db, db:
                db.executescript(_SCHEMA)
                db.execute(f"PRAGMA application_id={_APP_ID}")
                db.execute(f"PRAGMA user_version={_VERSION}")
                db.execute("INSERT INTO gate_identity VALUES (1,?)",
                           (_identity(store, lock.role),))
        return cls.open(store, journal, reservations, development_mode=True)

    @classmethod
    def open(cls, store, journal, reservations, *, development_mode=False):
        _dev(development_mode)
        CooperativeWorkerGate._validate_services(journal, reservations)
        if type(store) is not DualEngineGateStore or store.journal_store != journal.store:
            raise ValueError("Exact dual engine gate and bound journal required.")
        _uuid(store.gate_id)
        _attempt_limit(store.max_live_attempts)
        self = cls.__new__(cls)
        self.store, self._journal, self._reservations = store, journal, reservations
        self._guard = RLock()
        self._worker_serial = RLock()
        self._active = {}
        self._admitting = None
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(_SCHEMA)
            self._schema = _schema_rows(db)
        self._check()
        for role in _ROLES:
            with closing(self._connect(role)) as db:
                self._validate(db, role)
        return self

    def _check(self):
        root = self._reservations.store.path.parent
        _attempt_limit(self.store.max_live_attempts)
        if (self._journal.store != self.store.journal_store
                or self._reservations.store != self.store.journal_store.reservation_store
                or type(self.store.locks) is not tuple
                or len(self.store.locks) != len(_ROLES)):
            raise ValueError("Dual engine gate or service identity changed.")
        seen = set()
        for lock, role, name in zip(self.store.locks, _ROLES, _NAMES, strict=True):
            if (type(lock) is not EngineLockStore or lock.role != role
                    or lock.path != root / name
                    or _file_id(lock.path) != lock.file_identity
                    or lock.file_identity in seen):
                raise ValueError("Dual engine lock identity changed.")
            seen.add(lock.file_identity)

    def _connect(self, role):
        self._check()
        lock = self.store.locks[_ROLES.index(role)]
        db = sqlite3.connect(lock.path.as_uri() + "?mode=rw", uri=True, timeout=0)
        try:
            self._check()
            return db
        except BaseException:
            db.close()
            raise

    def _validate(self, db, role):
        self._check()
        if (db.execute("PRAGMA journal_mode").fetchone() != ("delete",)
                or db.execute("PRAGMA application_id").fetchone() != (_APP_ID,)
                or db.execute("PRAGMA user_version").fetchone() != (_VERSION,)
                or _schema_rows(db) != self._schema
                or db.execute("SELECT * FROM gate_identity").fetchall()
                    != [(1, _identity(self.store, role))]
                or db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]):
            raise ValueError("Dual engine gate identity, schema, format or integrity mismatch.")

    @contextmanager
    def _locked(self, role):
        with closing(self._connect(role)) as db:
            try:
                db.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if getattr(exc, "sqlite_errorcode", -1) & 255 in (
                        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise WorkerBusyError(f"Cooperating {role} lock is busy.") from exc
                raise
            try:
                self._validate(db, role)
                yield db
            finally:
                db.rollback()

    @contextmanager
    def hold_engine(self, kind):
        """Hold one engine lifetime; other kind may hold its own lock."""
        kind = _kind(kind)
        with self._locked(kind) as db:
            lease = _EngineLease(self, db, kind)
            with self._guard:
                if kind in self._active:
                    raise WorkerBusyError("Engine lifetime already held.")
                self._active[kind] = lease
            try:
                yield lease
            finally:
                with self._guard:
                    if self._active.get(kind) is lease:
                        del self._active[kind]

    @contextmanager
    def _worker_admission(self, lease):
        """Serialize same-handle synchronous worker admissions, not file I/O.

        The original nonblocking database admission remains authoritative.
        Competing handles/processes still refuse immediately; this bounded
        local mutex only prevents cooperating worker threads from racing
        each other at short start/stop boundaries.
        """
        if type(lease) is not _EngineLease or lease._gate is not self:
            raise ValueError("Exact engine lease from this gate required.")
        lease.verify()
        if not self._worker_serial.acquire(timeout=30):
            raise WorkerBusyError("Cooperating worker admission wait exceeded its bound.")
        try:
            with self.admission(lease) as capability:
                yield capability
        finally:
            self._worker_serial.release()

    @contextmanager
    def admission(self, lease):
        """Serialize a brief decision under an exact live engine lease.

        The returned capability permits reviewed synthetic journal transitions.
        Admission must never be held across a transfer or external worker.
        """
        if type(lease) is not _EngineLease or lease._gate is not self:
            raise ValueError("Exact engine lease from this gate required.")
        lease.verify()
        with self._locked("admission") as db:
            lease.verify()
            # Validate both lock databases, including the opposite engine.
            # A reserved lock permits read-only metadata checks.
            for role in _ROLES[1:]:
                with closing(self._connect(role)) as check:
                    self._validate(check, role)
            CooperativeWorkerGate._validate_services(self._journal, self._reservations)
            lease.verify()
            capability = _AdmissionLease(self, db, lease)
            with self._guard:
                if self._admitting is not None:
                    raise WorkerBusyError("Admission already held.")
                self._admitting = capability
            try:
                yield capability
            finally:
                with self._guard:
                    if self._admitting is capability:
                        self._admitting = None


class _EngineLease:
    def __init__(self, gate, db, kind):
        self._gate, self._db, self._kind = gate, db, kind
        self._thread = get_ident()
        self._ownership = None
        self._stopped = None

    @property
    def kind(self):
        return self._kind

    def verify(self):
        with self._gate._guard:
            if (self._thread != get_ident()
                    or self._gate._active.get(self._kind) is not self
                    or not self._db.in_transaction):
                raise RuntimeError("Exact live engine lease on its owning thread required.")
            self._gate._check()
            return self._kind


class _AdmissionLease:
    def __init__(self, gate, db, engine):
        self._gate, self._db, self._engine = gate, db, engine

    def verify(self):
        kind = self._engine.verify()
        with self._gate._guard:
            if self._gate._admitting is not self or not self._db.in_transaction:
                raise RuntimeError("Exact live admission lease required.")
            return kind


    def _plan(self):
        from .dual_engine_planner import plan_dual_engine
        return plan_dual_engine(self._gate._journal, development_mode=True,
                                max_live_attempts=self._gate.store.max_live_attempts)

    @staticmethod
    def _row(plan, job_id):
        if type(job_id) is not str:
            raise ValueError("Exact job identity required.")
        row = next((row for row in plan.rows if row.job.demand.job_id == job_id), None)
        if row is None:
            raise ValueError("Exact existing job required.")
        return row

    @staticmethod
    def _claim(row):
        if (row.claim is None or row.claim.reservation_id != row.job.reservation_id
                or row.claim.demand != row.job.demand):
            raise ValueError("Exact outstanding reservation required.")
        return row.claim

    def _owned(self, owner, *, stopped=False, plan=None):
        kind = self.verify()
        expected = self._engine._stopped if stopped else self._engine._ownership
        if type(owner) is not AttemptOwnership or owner is not expected:
            raise ValueError("Exact issued attempt ownership required.")
        row = self._row(self._plan() if plan is None else plan, owner.job_id)
        if (row.job.kind != kind
                or row.job.state != ("stopped" if stopped else "started")
                or row.job.attempt_id != owner.attempt_id
                or row.job.reservation_id != owner.reservation_id):
            raise ValueError("Exact current attempt state and identity required.")
        return row

    def _live_opposite(self, plan, kind):
        """Only a local, context-held capability may explain one started job.

        The registry guard is held by the caller; hold_engine cannot remove
        the opposite lease and release its lifetime transaction during this
        check. Never probe a different thread's SQLite connection or infer
        ownership from lock contention alone. Foreign handles/processes and
        historical attempts deliberately remain unreconciled blockers.
        """
        other = "extract" if kind == "download" else "download"
        active = self._gate._active.get(other)
        if active is None or active._ownership is None:
            raise ValueError("Unresolved attempt lacks exact live opposite-engine ownership.")
        token = active._ownership
        row = self._row(plan, token.job_id)
        if (row.job.kind != other or row.job.state != "started"
                or row.job.attempt_id != token.attempt_id
                or row.job.reservation_id != token.reservation_id
                or plan.blockers != (f"unresolved_attempt:{token.job_id}",)):
            raise ValueError("Unresolved scheduling evidence; reconcile first.")
        self._claim(row)
        return row

    def start_reviewed(self, reviewed, job_id, *, reason, confirmed=False):
        """Commit an exact reviewed start under the shared admission lock.

        First admission preserves global eligible FIFO. A second synthetic
        attempt requires the opposite engine's exact in-process live token,
        its sole unresolved started record, and disjoint role volume IDs.
        No actual file worker or cross-process parallel admission is enabled.
        """
        from .dual_engine_planner import SchedulingPlan

        if confirmed is not True:
            raise PermissionError("Explicit attempt start confirmation required.")
        with self._gate._guard:
            kind = self.verify()
            if self._engine._ownership is not None or self._engine._stopped is not None:
                raise RuntimeError("Current engine attempt must be stopped and released first.")
            if type(reviewed) is not SchedulingPlan:
                raise ValueError("Exact reviewed scheduling plan required.")
            current = self._plan()
            if current != reviewed:
                raise ValueError("Scheduling evidence changed; review again.")
            candidate = self._row(current, job_id)
            if candidate.job.kind != kind or candidate.job.state != "reserved":
                raise ValueError("Exact reserved job for this engine required.")
            self._claim(candidate)
            if not current.blockers:
                if not current.proposed or current.proposed[0] != candidate:
                    raise ValueError("First proposed FIFO candidate required.")
            else:
                # A compatible engine lease alone is not work. A conservative
                # gate permits at most ONE durably started attempt, including
                # when an opposite lease exists for sequential linked I/O.
                # Even unresolved stopped attempts still block new admission.
                if self._gate.store.max_live_attempts == 1:
                    raise ValueError("Conservative attempt limit: settle or reconcile existing attempt first.")
                active = self._live_opposite(current, kind)
                head = next((row for row in current.rows
                             if row.job.kind == kind
                             and row.job.state in ("queued", "reserved")), None)
                if head != candidate:
                    raise ValueError("Exact reserved engine FIFO head required.")
                if set(active.volumes).intersection(candidate.volumes):
                    raise ValueError("Candidate shares a logical volume with the live attempt.")
            journal = self._gate._journal
            preview = journal.preview_transition(job_id, "start", reason=reason)
            if self._plan() != current:
                raise ValueError("Scheduling evidence changed before admission.")
            self.verify()
            result = journal.confirm(preview, confirmed=True)
            saved = result.saved.record
            owner = AttemptOwnership(job_id, saved.reservation_id, saved.attempt_id)
            self._engine._ownership = owner
            return owner

    def verify_ownership(self, owner):
        """Read-only exact issued started-job and outstanding-claim evidence."""
        with self._gate._guard:
            row = self._owned(owner)
            self._claim(row)
            return row.job, row.volumes

    def stop(self, owner, *, outcome, reason, writes_stopped=False, confirmed=False):
        """Persist stopped outcome; retain reservation and exact lease token."""
        if writes_stopped is not True or confirmed is not True:
            raise PermissionError("Explicit stopped-write attestation and confirmation required.")
        with self._gate._guard:
            current = self._plan()
            row = self._owned(owner, plan=current)
            self._claim(row)
            journal = self._gate._journal
            preview = journal.preview_transition(owner.job_id, "stop", reason=reason,
                                                 outcome=outcome)
            if self._plan() != current:
                raise ValueError("Scheduling evidence changed before stop.")
            self.verify()
            result = journal.confirm(preview, confirmed=True, writes_stopped=True)
            self._engine._ownership = None
            self._engine._stopped = owner
            return result

    def release_stopped(self, owner, *, reason, writes_stopped=False, confirmed=False):
        """Release only this exact stopped attempt's outstanding reservation."""
        if writes_stopped is not True or confirmed is not True:
            raise PermissionError("Explicit stopped-write attestation and confirmation required.")
        with self._gate._guard:
            current = self._plan()
            row = self._owned(owner, stopped=True, plan=current)
            claim = self._claim(row)
            ledger = self._gate._reservations
            preview = ledger.preview_release(owner.reservation_id, reason=_reason(
                f"Dual gate {self._gate.store.gate_id}, job {owner.job_id}, "
                f"attempt {owner.attempt_id}: {_reason(reason)}"))
            if preview.reservation != claim or self._plan() != current:
                raise ValueError("Exact stopped reservation or scheduling evidence changed.")
            self.verify()
            return ledger.confirm_release(preview, confirmed=True, writes_stopped=True)

    def acknowledge_release(self, owner, *, reason, confirmed=False):
        """Finish the stopped record only after exact durable release evidence."""
        if confirmed is not True:
            raise PermissionError("Explicit release acknowledgement required.")
        with self._gate._guard:
            current = self._plan()
            row = self._owned(owner, stopped=True, plan=current)
            if row.claim is not None:
                raise ValueError("Exact recorded reservation release required.")
            journal = self._gate._journal
            preview = journal.preview_transition(owner.job_id, "ack_release", reason=reason)
            if self._plan() != current:
                raise ValueError("Scheduling evidence changed before acknowledgement.")
            self.verify()
            result = journal.confirm(preview, confirmed=True)
            self._engine._stopped = None
            return result


    def recover_reviewed(self, reviewed, job_id, attempt_id, reservation_id, *,
                         reason, writes_stopped=False, confirmed=False):
        """Reconcile a single exact historical attempt under its engine lock.

        A newly acquired lifetime lock does not establish stopped writes.
        The caller must supply independent quiescence evidence and explicitly
        confirm. A started record becomes interrupted; a stopped record is
        adopted read-only for release/acknowledgement. Never release or retry
        automatically. The opposite engine's history and claim are untouched.
        """
        from .dual_engine_planner import SchedulingPlan
        from .persistent_job_journal import _claim_events

        if writes_stopped is not True or confirmed is not True:
            raise PermissionError("Independent stopped-write attestation and confirmation required.")
        reason = _reason(reason)
        _uuid(attempt_id)
        _uuid(reservation_id)
        with self._gate._guard:
            kind = self.verify()
            if self._engine._ownership is not None or self._engine._stopped is not None:
                raise RuntimeError("Current engine attempt must be stopped and released first.")
            if type(reviewed) is not SchedulingPlan:
                raise ValueError("Exact reviewed scheduling plan required.")
            current = self._plan()
            if current != reviewed:
                raise ValueError("Scheduling evidence changed; review again.")
            row = self._row(current, job_id)
            job = row.job
            if (job.kind != kind or job.state not in ("started", "stopped")
                    or job.attempt_id != attempt_id or job.reservation_id != reservation_id):
                raise ValueError("Exact historical engine, attempt and reservation required.")
            unresolved = tuple(r for r in current.rows if r.job.kind == kind
                               and r.job.state in ("started", "stopped"))
            if unresolved != (row,):
                raise ValueError("Ambiguous historical engine attempts; reconcile separately.")
            if any(not blocker.startswith("unresolved_attempt:") for blocker in current.blockers):
                raise ValueError("Unmatched or missing reservation evidence; reconcile separately.")
            journal = self._gate._journal
            if job.state == "started":
                self._claim(row)
                preview = journal.preview_transition(job_id, "stop", reason=reason,
                                                     outcome="interrupted")
                if self._plan() != current:
                    raise ValueError("Scheduling evidence changed before recovery.")
                self.verify()
                journal.confirm(preview, confirmed=True, writes_stopped=True)
            else:
                # A previous release may have committed before acknowledgement.
                # Verify its exact durable identity instead of repeating it.
                if row.claim is not None:
                    self._claim(row)
                else:
                    ledger = self._gate._reservations.history()
                    events = _claim_events(ledger, job.demand, reservation_id)
                    if (len(events) != 2 or events[0].action != "admit"
                            or events[0].revision != job.admission_revision
                            or events[1].action != "release"):
                        raise ValueError("Exact historical reservation release required.")
                if self._plan() != current:
                    raise ValueError("Scheduling evidence changed before recovery.")
                self.verify()
            owner = AttemptOwnership(job_id, reservation_id, attempt_id)
            self._engine._stopped = owner
            return owner
