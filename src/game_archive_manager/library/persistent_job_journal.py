"""Development-only durable job lifecycle, separate from the reservation ledger.

Records intent and historical outcomes, not live process state. No worker is
launched, resumed, joined or stopped here. The two stores are not an atomic
cross-database transaction; callers must provide actual worker exclusion before
using any lifecycle evidence to run workers or release capacity.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from tempfile import mkdtemp, mkstemp
from threading import RLock
from uuid import uuid4

from .persistent_drive_registry import _now, _ordinary_path, _schema_rows
from .persistent_storage_reservations import (
    PersistentStorageReservations, ReservationStore, _file_id, _identity as _reservation_identity,
    _json, _reason, _uuid,
)
from .reservation_reconciliation import JobEvidence, JobSnapshot
from .storage_reservation import ByteBudget, StorageDemand

_APP_ID = 0x47414D4A
_PREFIX = "gam-job-fixture-"
_FILENAME = "jobs.sqlite3"
_SCHEMA = """
CREATE TABLE store_identity (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    identity_json TEXT NOT NULL
);
CREATE TABLE job_history (
    revision INTEGER PRIMARY KEY CHECK(revision>0),
    payload_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
"""


def _dev(value):
    if value is not True:
        raise PermissionError("Explicit development-only job journal opt-in required.")


def _revision(value, *, zero=False):
    if type(value) is not int or not (0 if zero else 1) <= value <= 2**63 - 1:
        raise ValueError("Invalid journal or reservation revision.")
    return value


@dataclass(frozen=True)
class JobJournalStore:
    path: Path
    journal_id: str
    file_identity: tuple[int, int]
    reservation_store: ReservationStore


def _identity(store):
    return _json([str(store.path), store.journal_id, store.file_identity,
                  _reservation_identity(store.reservation_store)])


@dataclass(frozen=True)
class JobRecord:
    demand: StorageDemand
    kind: str
    state: str
    reservation_id: str | None = None
    admission_revision: int | None = None
    attempt_id: str | None = None
    outcome: str | None = None
    release_revision: int | None = None


@dataclass(frozen=True)
class JobEvent:
    revision: int
    action: str
    record: JobRecord
    ledger_revision: int
    reason: str
    recorded_at: str


@dataclass(frozen=True)
class JobPreview:
    previous_history: tuple[JobEvent, ...]
    reservation_history: tuple
    event: JobEvent


@dataclass(frozen=True)
class JobResult:
    saved: JobEvent
    backup_path: Path


def _queued(demand, kind):
    if type(demand) is not StorageDemand or type(kind) is not str or kind not in ("download", "extract"):
        raise ValueError("Exact job demand and supported kind required.")
    return JobRecord(demand, kind, "queued")


def _next(previous, action, *, demand=None, kind=None, claim=None, attempt=None,
          outcome=None, release=None):
    if action == "queue" and previous is None:
        return _queued(demand, kind)
    if previous is None:
        raise ValueError("Exact existing job required.")
    state = previous.state
    if action == "bind" and state == "queued":
        rid, rev = claim
        return replace(previous, state="reserved", reservation_id=_uuid(rid),
                       admission_revision=_revision(rev))
    if action == "start" and state == "reserved":
        return replace(previous, state="started", attempt_id=_uuid(attempt))
    if action == "stop" and (state == "started" or (state == "reserved" and outcome == "cancelled")):
        if type(outcome) is not str or outcome not in ("completed", "failed", "interrupted", "cancelled"):
            raise ValueError("Explicit supported attempt outcome required.")
        return replace(previous, state="stopped", outcome=outcome)
    if action == "ack_release" and state == "stopped":
        if _revision(release) <= previous.admission_revision:
            raise ValueError("Release must follow the exact admission.")
        return replace(previous, state="finished", release_revision=release)
    if action == "retry" and state == "finished" and previous.outcome in ("failed", "interrupted"):
        return _queued(previous.demand, previous.kind)
    if action == "cancel_queued" and state == "queued":
        return replace(previous, state="cancelled", outcome="cancelled")
    raise ValueError("Invalid job lifecycle transition.")


def _payload(event):
    return _json(dict(action=event.action, record=asdict(event.record),
                      ledger_revision=event.ledger_revision, reason=event.reason))


def _decode(revision, raw, stamp):
    try:
        item = json.loads(raw)
        rec = item["record"]
        d = rec["demand"]
        demand = StorageDemand(d["job_id"], **{role: ByteBudget(**d[role])
                               for role in ("download", "output", "scratch")})
        record = JobRecord(**dict(rec, demand=demand))
        event = JobEvent(revision, item["action"], record, item["ledger_revision"], item["reason"], stamp)
        if (datetime.fromisoformat(stamp).utcoffset() != timezone.utc.utcoffset(None)
                or _payload(event) != raw):
            raise ValueError("Noncanonical job event.")
        return event
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        raise ValueError("Invalid stored job event.") from exc


def _replay(history):
    jobs, claims, attempts = {}, set(), set()
    ledger_revision = 0
    for index, event in enumerate(history, 1):
        record = event.record
        if (event.revision != index or _revision(event.ledger_revision, zero=True) < ledger_revision
                or _reason(event.reason) != event.reason):
            raise ValueError("Invalid job revision or audit evidence.")
        ledger_revision = event.ledger_revision
        job_id = record.demand.job_id
        expected = _next(jobs.get(job_id), event.action, demand=record.demand,
                         kind=record.kind, claim=(record.reservation_id, record.admission_revision),
                         attempt=record.attempt_id, outcome=record.outcome, release=record.release_revision)
        # Canonical serialized comparison also distinguishes booleans from integers.
        if _json(asdict(expected)) != _json(asdict(record)):
            raise ValueError("Job event changes unrelated lifecycle fields.")
        if event.action == "bind":
            if record.reservation_id in claims:
                raise ValueError("Reservation already used in job history.")
            claims.add(record.reservation_id)
        if event.action == "start":
            if record.attempt_id in attempts:
                raise ValueError("Attempt identity already used in job history.")
            attempts.add(record.attempt_id)
        jobs[job_id] = record
    return tuple(jobs[key] for key in sorted(jobs))


def _claim_events(history, demand, rid):
    events = tuple(e for e in history if e.reservation.reservation_id == rid)
    if not events or any(e.reservation.demand != demand for e in events):
        raise ValueError("Exact reservation and role budgets required.")
    return events


def _validate_ledger(history, ledger):
    """Validate historical links against the exact ledger, not just current claims."""
    for event in history:
        if event.ledger_revision > len(ledger):
            raise ValueError("Reservation history missing reviewed revisions.")
        rec = event.record
        if rec.reservation_id is None:
            continue
        events = _claim_events(ledger[:event.ledger_revision], rec.demand, rec.reservation_id)
        if events[0].action != "admit" or events[0].revision != rec.admission_revision:
            raise ValueError("Job admission evidence does not match reservation history.")
        if event.action in ("bind", "start") and events[-1].action != "admit":
            raise ValueError("Job binding/start requires an outstanding reservation.")
        if rec.release_revision is not None and (events[-1].action != "release"
                or events[-1].revision != rec.release_revision):
            raise ValueError("Job release evidence does not match reservation history.")


class PersistentJobJournal:
    """Explicit fixture journal; append-only state changes, no worker authority."""

    def __init__(self):
        raise TypeError("Use explicit create() or open().")

    @classmethod
    def create(cls, reservations, *, development_mode=False):
        _dev(development_mode)
        if type(reservations) is not PersistentStorageReservations:
            raise ValueError("Exact development reservation service required.")
        reservations.history()
        root = _ordinary_path(reservations.store.fixture_root)
        folder = Path(mkdtemp(prefix=_PREFIX, dir=root)).resolve(strict=True)
        path = folder / _FILENAME
        with path.open("xb"):
            pass
        store = JobJournalStore(path, str(uuid4()), _file_id(path), reservations.store)
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.executescript(_SCHEMA)
            db.execute(f"PRAGMA application_id={_APP_ID}")
            db.execute("PRAGMA user_version=1")
            db.execute("INSERT INTO store_identity VALUES (1,?)", (_identity(store),))
        return cls.open(store, reservations, development_mode=True)

    @classmethod
    def open(cls, store, reservations, *, development_mode=False):
        _dev(development_mode)
        if (type(store) is not JobJournalStore or type(reservations) is not PersistentStorageReservations
                or store.reservation_store != reservations.store):
            raise ValueError("Exact job journal and bound reservation store required.")
        _uuid(store.journal_id)
        root = _ordinary_path(reservations.store.fixture_root)
        if (not isinstance(store.path, Path) or store.path.name != _FILENAME
                or store.path.parent.parent != root or not store.path.parent.name.startswith(_PREFIX)
                or _file_id(store.path) != store.file_identity):
            raise ValueError("Job journal path or file identity does not match.")
        self = cls.__new__(cls)
        self.store, self._reservations = store, reservations
        self._lock = RLock()
        self._closed = False
        self._issued = None
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(_SCHEMA)
            self._schema = _schema_rows(db)
        self.history()
        return self

    def close(self):
        with self._lock:
            self._closed = True
            self._issued = None

    def _check(self):
        if self._closed:
            raise RuntimeError("Job journal is closed.")
        if _file_id(self.store.path) != self.store.file_identity:
            raise ValueError("Job journal file identity changed.")
        if self._reservations.store != self.store.reservation_store:
            raise ValueError("Bound reservation store changed.")

    def _connect(self, *, write=False):
        self._check()
        db = sqlite3.connect(self.store.path.as_uri() + ("?mode=rw" if write else "?mode=ro"),
                             uri=True, timeout=10)
        try:
            if not write:
                db.execute("PRAGMA query_only=ON")
            self._check()
            return db
        except Exception:
            db.close()
            raise

    def _read(self, db):
        if (db.execute("PRAGMA application_id").fetchone() != (_APP_ID,)
                or db.execute("PRAGMA user_version").fetchone() != (1,)
                or _schema_rows(db) != self._schema
                or db.execute("SELECT * FROM store_identity").fetchall() != [(1, _identity(self.store))]
                or db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]):
            raise ValueError("Job journal identity, format, schema or integrity mismatch.")
        history = tuple(_decode(*row) for row in db.execute(
            "SELECT revision,payload_json,recorded_at FROM job_history ORDER BY revision"))
        _replay(history)
        return history

    def _evidence(self):
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            history = self._read(db)
            ledger = self._reservations.history()
            _validate_ledger(history, ledger)
            self._check()
            return history, ledger

    def history(self):
        with self._lock:
            return self._evidence()[0]

    @property
    def jobs(self):
        return _replay(self.history())

    def snapshot(self):
        """Historical-only reconciliation evidence; never authorize a release.

        Completeness is false even with a valid journal: external writer
        exclusion and fresh observation are not established by this service.
        """
        history = self.history()
        jobs = tuple(JobEvidence(job.demand,
                    job.reservation_id if job.state in ("reserved", "started", "stopped") else None,
                    "pending" if job.state in ("queued", "reserved") else "unknown")
                    for job in _replay(history))
        return JobSnapshot(self.store.reservation_store.store_id, self.store.reservation_store.scope,
                           len(history), False, jobs)

    def _issue(self, history, ledger, action, record, reason):
        event = JobEvent(len(history) + 1, action, record, len(ledger), _reason(reason), _now())
        _replay((*history, event))
        _validate_ledger((*history, event), ledger)
        self._issued = JobPreview(history, ledger, event)
        return self._issued

    def preview_queue(self, demand, kind, *, reason):
        with self._lock:
            self._issued = None
            history, ledger = self._evidence()
            record = _queued(demand, kind)
            if any(job.demand.job_id == demand.job_id for job in _replay(history)):
                raise ValueError("Job identity already exists; use the recorded lifecycle.")
            return self._issue(history, ledger, "queue", record, reason)

    def preview_transition(self, job_id, action, *, reason, reservation_id=None, outcome=None):
        with self._lock:
            self._issued = None
            if (type(action) is not str or action not in
                    ("bind", "start", "stop", "ack_release", "retry", "cancel_queued")
                    or (action == "bind") != (reservation_id is not None)
                    or (action == "stop") != (outcome is not None)):
                raise ValueError("Explicit action and applicable parameters required.")
            history, ledger = self._evidence()
            previous = next((j for j in _replay(history) if j.demand.job_id == job_id), None)
            if previous is None:
                raise ValueError("Exact existing job required.")
            claim = release = attempt = None
            if action == "bind":
                events = _claim_events(ledger, previous.demand, _uuid(reservation_id))
                if events[-1].action != "admit":
                    raise ValueError("Binding requires an outstanding reservation.")
                claim = reservation_id, events[0].revision
            elif action == "start":
                attempt = str(uuid4())
            elif action == "ack_release":
                events = _claim_events(ledger, previous.demand, previous.reservation_id)
                if events[-1].action != "release":
                    raise ValueError("Exact recorded reservation release required.")
                release = events[-1].revision
            record = _next(previous, action, claim=claim, attempt=attempt, outcome=outcome, release=release)
            return self._issue(history, ledger, action, record, reason)

    def _backup(self, history):
        fd, name = mkstemp(prefix="pre_job.", suffix=".sqlite3", dir=self.store.path.parent)
        os.close(fd)
        path = Path(name)
        with closing(self._connect()) as source, closing(sqlite3.connect(path)) as target:
            source.backup(target)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as check:
            check.execute("PRAGMA query_only=ON")
            if self._read(check) != history:
                raise ValueError("Job backup does not match reviewed history.")
        return path

    def confirm(self, preview, *, confirmed=False, writes_stopped=False):
        if confirmed is not True:
            raise PermissionError("Explicit job transition confirmation required.")
        with self._lock:
            if type(preview) is not JobPreview or preview is not self._issued:
                raise ValueError("Exact current issued job preview required.")
            if preview.event.action == "stop" and writes_stopped is not True:
                raise PermissionError("Independent stopped-write attestation required.")
            self._issued = None
            with closing(self._connect(write=True)) as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    history = self._read(db)
                    ledger = self._reservations.history()
                    if history != preview.previous_history or ledger != preview.reservation_history:
                        raise ValueError("Job or reservation history changed; preview again.")
                    event = preview.event
                    expected = (*history, event)
                    _replay(expected)
                    _validate_ledger(expected, ledger)
                    backup = self._backup(history)
                    db.execute("INSERT INTO job_history VALUES (?,?,?)",
                               (event.revision, _payload(event), event.recorded_at))
                    if self._read(db) != expected or self._reservations.history() != ledger:
                        raise ValueError("Job history or reservation evidence changed before commit.")
                    self._check()
                    db.commit()
                    return JobResult(event, backup)
                except Exception:
                    db.rollback()
                    raise
