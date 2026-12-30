"""Development-only durable advisory reservations, with append-only replay.

A reopened store retains every outstanding claim. Neither process death nor
absence of a job is proof that its writes have stopped. No job resumption,
automatic expiration, actual allocation or production startup integration.
One SQLite store coordinates cooperating handles, not external writers or
independently created ledgers. The caller supplies trusted capacity evidence.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import stat
from tempfile import mkdtemp, mkstemp
from threading import RLock
from uuid import UUID, uuid4

from .drive_identity import DriveRegistryView
from .reservation_reconciliation import JobSnapshot, reconcile_job_evidence
from .persistent_drive_registry import _now, _ordinary_path, _schema_rows, _scope
from .storage_reservation import (
    ByteBudget, CapacityEvidence, CapacityReading, CapacityScope, Reservation,
    ReservationDecision, StorageDemand, _bytes, _evaluate_budget, _observe, _validate_scopes,
)

_APP_ID = 0x47414D52
_PREFIX = "gam-reservation-fixture-"
_FILENAME = "reservations.sqlite3"
_SCHEMA = """
CREATE TABLE store_identity (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    identity_json TEXT NOT NULL
);
CREATE TABLE reservation_history (
    revision INTEGER PRIMARY KEY CHECK(revision>0),
    payload_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
"""


def _dev(value):
    if value is not True:
        raise PermissionError("Explicit development-only reservation storage opt-in required.")


def _file_id(path):
    info = _ordinary_path(path).stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_ino:
        raise ValueError("An ordinary singly linked reservation database is required.")
    return info.st_dev, info.st_ino


def _json(value):
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def _uuid(value):
    if not isinstance(value, str) or str(UUID(value)) != value:
        raise ValueError("Invalid reservation identifier.")
    return value


def _reason(value):
    if (not isinstance(value, str) or not value.strip() or len(value) > 4096
            or any(ord(c) < 32 for c in value)):
        raise ValueError("An explicit nonblank reconciliation reason is required.")
    return value.strip()


@dataclass(frozen=True)
class ReservationStore:
    path: Path
    store_id: str
    scope: str
    fixture_root: Path
    file_identity: tuple[int, int]
    safety_floor_bytes: int


def _identity(store):
    return _json([str(store.path), store.store_id, store.scope, str(store.fixture_root),
                  store.file_identity, store.safety_floor_bytes])


@dataclass(frozen=True)
class ReservationEvent:
    revision: int
    action: str
    reservation: Reservation
    evidence: tuple[CapacityEvidence, ...]
    reason: str | None
    recorded_at: str


@dataclass(frozen=True)
class AdmissionPreview:
    previous_history: tuple[ReservationEvent, ...]
    demand: StorageDemand
    scopes: tuple[CapacityScope, ...]


@dataclass(frozen=True)
class ReleasePreview:
    previous_history: tuple[ReservationEvent, ...]
    reservation: Reservation
    reason: str


@dataclass(frozen=True)
class ReconciledReleasePreview:
    previous_history: tuple[ReservationEvent, ...]
    reservation: Reservation
    reason: str
    snapshot: JobSnapshot


@dataclass(frozen=True)
class AdmissionResult:
    decision: ReservationDecision
    saved: ReservationEvent | None
    backup_path: Path | None


@dataclass(frozen=True)
class ReleaseResult:
    saved: ReservationEvent
    backup_path: Path


def _payload(event):
    return _json({"action": event.action, "reservation": asdict(event.reservation),
                  "evidence": [asdict(e) for e in event.evidence], "reason": event.reason})


def _decode(revision, raw, stamp):
    try:
        data = json.loads(raw)
        res = data["reservation"]
        d = res["demand"]
        demand = StorageDemand(d["job_id"], **{role: ByteBudget(**d[role])
                               for role in ("download", "output", "scratch")})
        token = Reservation(_uuid(res["reservation_id"]), demand)
        evidence = tuple(CapacityEvidence(CapacityScope(**e["scope"]),
                         CapacityReading(**e["reading"]), e["reason"]) for e in data["evidence"])
        event = ReservationEvent(revision, data["action"], token, evidence, data["reason"], stamp)
        if (datetime.fromisoformat(stamp).utcoffset() != timezone.utc.utcoffset(None)
                or _payload(event) != raw):
            raise ValueError("Noncanonical reservation record.")
        return event
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
        raise ValueError("Invalid stored reservation event.") from exc


def _replay(history, floor):
    active, seen = {}, set()
    for index, event in enumerate(history, 1):
        token = event.reservation
        demand = token.demand
        if event.revision != index:
            raise ValueError("Invalid reservation revision sequence.")
        if event.action == "admit":
            if (token.reservation_id in seen or demand.job_id in active
                    or demand.unknown_roles or not demand.totals or event.reason is not None):
                raise ValueError("Invalid admission transition.")
            scopes = tuple(e.scope for e in event.evidence)
            _validate_scopes(scopes, demand)
            if (set(s.volume_id for s in scopes) != {vid for vid, _ in demand.totals}
                    or any(e.reason is not None or type(e.reading) is not CapacityReading
                           for e in event.evidence)):
                raise ValueError("Invalid admission capacity evidence.")
            status, _ = _evaluate_budget(demand, event.evidence, active.values(), floor)
            if status != "reserved":
                raise ValueError("Historical admission exceeds recorded capacity.")
            seen.add(token.reservation_id)
            active[demand.job_id] = token
        elif event.action == "release":
            if (active.get(demand.job_id) != token or event.evidence
                    or _reason(event.reason) != event.reason):
                raise ValueError("Invalid release transition.")
            del active[demand.job_id]
        else:
            raise ValueError("Unknown reservation event.")
    return tuple(active.values())


class PersistentStorageReservations:
    """Explicit synthetic store; all successful changes are backed up and audited."""

    def __init__(self):
        raise TypeError("Use explicit create() or open().")

    @classmethod
    def create(cls, fixture_root, scope, *, safety_floor_bytes, development_mode=False):
        _dev(development_mode)
        scope = _scope(scope)
        floor = _bytes(safety_floor_bytes, "Safety floor")
        root = _ordinary_path(Path(fixture_root))
        if not root.is_dir():
            raise ValueError("An existing synthetic fixture directory is required.")
        folder = Path(mkdtemp(prefix=_PREFIX, dir=root)).resolve(strict=True)
        path = folder / _FILENAME
        with path.open("xb"):
            pass
        store = ReservationStore(path, str(uuid4()), scope, root, _file_id(path), floor)
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.executescript(_SCHEMA)
            db.execute(f"PRAGMA application_id={_APP_ID}")
            db.execute("PRAGMA user_version=1")
            db.execute("INSERT INTO store_identity VALUES (1,?)", (_identity(store),))
        return cls.open(store, scope, development_mode=True)

    @classmethod
    def open(cls, store, scope, *, development_mode=False):
        _dev(development_mode)
        if type(store) is not ReservationStore or _scope(scope) != store.scope:
            raise ValueError("Exact reservation store and matching scope required.")
        _uuid(store.store_id)
        _bytes(store.safety_floor_bytes, "Safety floor")
        if not isinstance(store.path, Path) or not isinstance(store.fixture_root, Path):
            raise ValueError("Exact fixture paths required.")
        root = _ordinary_path(store.fixture_root)
        if (not root.is_dir() or store.path.name != _FILENAME or store.path.parent.parent != root
                or not store.path.parent.name.startswith(_PREFIX)
                or _file_id(store.path) != store.file_identity):
            raise ValueError("Reservation store path or file identity does not match.")
        self = cls.__new__(cls)
        self.store = store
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
            raise RuntimeError("Reservation store is closed.")
        if _file_id(self.store.path) != self.store.file_identity:
            raise ValueError("Reservation store file identity changed.")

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
                or db.execute("SELECT * FROM store_identity").fetchall() != [(1, _identity(self.store))]):
            raise ValueError("Reservation store identity, format or schema mismatch.")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Reservation store integrity check failed.")
        events = tuple(_decode(revision, raw, stamp) for revision, raw, stamp in db.execute(
            "SELECT revision,payload_json,recorded_at FROM reservation_history ORDER BY revision"))
        _replay(events, self.store.safety_floor_bytes)
        return events

    def history(self):
        with self._lock, closing(self._connect()) as db:
            db.execute("BEGIN")
            result = self._read(db)
            self._check()
            return result

    @property
    def outstanding(self):
        """Unresolved active claims, not proof of running or stopped writers."""
        return _replay(self.history(), self.store.safety_floor_bytes)

    def _job_report(self, snapshot, history):
        return reconcile_job_evidence(snapshot, store_id=self.store.store_id,
            scope=self.store.scope, history_revision=len(history),
            outstanding=_replay(history, self.store.safety_floor_bytes))

    def reconcile_jobs(self, snapshot):
        """Read-only report; every outstanding claim remains reserved."""
        with self._lock:
            return self._job_report(snapshot, self.history())

    def preview_reconciled_release(self, snapshot, reservation_id, *, reason):
        """Only a complete, exact matched-stopped snapshot is reviewable.

        The caller must still independently establish quiescence and attest
        that no writes can restart during confirmation. The snapshot is not
        a process monitor or a scheduler lock.
        """
        with self._lock:
            self._issued = None
            _uuid(reservation_id)
            reason = _reason(reason)
            history = self.history()
            report = self._job_report(snapshot, history)
            row = next((row for row in report.rows if row.reservation is not None
                        and row.reservation.reservation_id == reservation_id), None)
            if row is None or not row.release_review_available:
                raise ValueError("Complete exact matched-stopped job evidence required.")
            audit_reason = _reason(f"Job reconciliation (snapshot revision {snapshot.revision}, "
                                   f"reported stopped): {reason}")
            self._issued = ReconciledReleasePreview(history, row.reservation, audit_reason, snapshot)
            return self._issued

    def preview_admission(self, demand, scopes):
        with self._lock:
            self._issued = None
            if type(demand) is not StorageDemand:
                raise ValueError("Exact job demand required.")
            _validate_scopes(scopes, demand)
            if not demand.unknown_roles and not demand.totals:
                raise ValueError("An entirely zero-byte demand cannot reserve space.")
            history = self.history()
            if any(r.demand.job_id == demand.job_id for r in _replay(history, self.store.safety_floor_bytes)):
                raise ValueError("Job already has an outstanding reservation.")
            self._issued = AdmissionPreview(history, demand, scopes)
            return self._issued

    def preview_release(self, reservation_id, *, reason):
        with self._lock:
            self._issued = None
            _uuid(reservation_id)
            reason = _reason(reason)
            history = self.history()
            token = next((r for r in _replay(history, self.store.safety_floor_bytes)
                          if r.reservation_id == reservation_id), None)
            if token is None:
                raise ValueError("Exact outstanding reservation ID required.")
            self._issued = ReleasePreview(history, token, reason)
            return self._issued

    def _require_preview(self, preview, kind):
        if type(preview) is not kind or preview is not self._issued:
            raise ValueError("Exact current issued reservation preview required.")

    def _backup(self, history):
        fd, name = mkstemp(prefix="pre_reservation.", suffix=".sqlite3", dir=self.store.path.parent)
        os.close(fd)
        path = Path(name)
        with closing(self._connect()) as source, closing(sqlite3.connect(path)) as target:
            source.backup(target)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as check:
            check.execute("PRAGMA query_only=ON")
            if self._read(check) != history:
                raise ValueError("Reservation backup does not match reviewed history.")
        return path

    def _save(self, db, history, event):
        backup = self._backup(history)
        db.execute("INSERT INTO reservation_history VALUES (?,?,?)",
                   (event.revision, _payload(event), event.recorded_at))
        if self._read(db) != (*history, event):
            raise ValueError("Unexpected reservation history after insert.")
        self._check()
        db.commit()
        self._issued = None
        return backup

    def confirm_admission(self, preview, *, view, provider, capacity_authorized=False, confirmed=False):
        """Confirm the requested budgets; sample capacity anew inside writer transaction.

        Capacity is not part of the preview and may change. A deferral writes no
        event or backup. Retry with a new preview. No claim is an OS allocation.
        """
        if confirmed is not True or capacity_authorized is not True:
            raise PermissionError("Explicit admission and capacity authorization required.")
        if type(view) is not DriveRegistryView:
            raise ValueError("Exact volume view required.")
        with self._lock:
            self._require_preview(preview, AdmissionPreview)
            with closing(self._connect(write=True)) as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    history = self._read(db)
                    if history != preview.previous_history:
                        raise ValueError("Reservation history changed; preview again.")
                    active = _replay(history, self.store.safety_floor_bytes)
                    demand = preview.demand
                    if demand.unknown_roles:
                        decision = ReservationDecision(demand, "deferred_unknown_size", demand.unknown_roles,
                                                       (), (), None)
                    else:
                        observed = tuple(_observe(view, scope, provider) for scope in preview.scopes)
                        status, rows = _evaluate_budget(demand, observed, active, self.store.safety_floor_bytes)
                        token = Reservation(str(uuid4()), demand) if status == "reserved" else None
                        decision = ReservationDecision(demand, status, (), observed, rows, token)
                    if not decision.admitted:
                        db.rollback()
                        self._issued = None
                        return AdmissionResult(decision, None, None)
                    event = ReservationEvent(len(history) + 1, "admit", decision.reservation,
                                             decision.evidence, None, _now())
                    return AdmissionResult(decision, event, self._save(db, history, event))
                except Exception:
                    db.rollback()
                    raise

    def confirm_release(self, preview, *, writes_stopped=False, confirmed=False):
        """Owner explicitly attests that writers have stopped; no capacity probe."""
        return self._confirm_release(preview, ReleasePreview, None, writes_stopped, confirmed)

    def confirm_reconciled_release(self, preview, *, current_snapshot,
                                   writes_stopped=False, confirmed=False):
        """Require freshly supplied unchanged evidence and explicit quiescence.

        The caller must hold its own worker exclusion across confirmation;
        this store locks only reservation history, not external job writers.
        """
        return self._confirm_release(preview, ReconciledReleasePreview, current_snapshot,
                                     writes_stopped, confirmed)

    def _confirm_release(self, preview, kind, current_snapshot, writes_stopped, confirmed):
        if confirmed is not True or writes_stopped is not True:
            raise PermissionError("Explicit release confirmation and stopped-write attestation required.")
        with self._lock:
            self._require_preview(preview, kind)
            with closing(self._connect(write=True)) as db:
                db.execute("BEGIN IMMEDIATE")
                try:
                    history = self._read(db)
                    if history != preview.previous_history:
                        raise ValueError("Reservation history changed; preview again.")
                    if kind is ReconciledReleasePreview:
                        if type(current_snapshot) is not JobSnapshot or current_snapshot != preview.snapshot:
                            self._issued = None
                            raise ValueError("Job snapshot changed; preview again.")
                        report = self._job_report(current_snapshot, history)
                        if not any(row.reservation == preview.reservation and row.release_review_available
                                   for row in report.rows):
                            raise ValueError("Complete exact matched-stopped job evidence required.")
                    event = ReservationEvent(len(history) + 1, "release", preview.reservation,
                                             (), preview.reason, _now())
                    return ReleaseResult(event, self._save(db, history, event))
                except Exception:
                    db.rollback()
                    raise
