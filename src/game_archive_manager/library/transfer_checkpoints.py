"""Development-only durable checkpoint evidence for synthetic transfers.

A checkpoint follows fsync of the exact ordinary output file. On reopen the
file is compared to the immutable source prefix, not trusted from its length.
The journal is not atomic with the worker's job journal or output filesystem.
Unrecorded tails, missing or inconsistent evidence are never repaired here.
Resume may bind a fresh, explicitly reviewed retry to the exact prior output.
No automatic release, deletion, finalization or production integration.
"""
from contextlib import closing
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
from tempfile import mkstemp

from .cooperative_worker_gate import CooperativeWorkerGate, WorkerGateStore, AttemptOwnership
from .persistent_drive_registry import _now, _ordinary_path, _schema_rows
from .persistent_storage_reservations import _file_id, _json, _uuid

_APP_ID = 0x47414D43
_DB = "checkpoints.sqlite3"
_PART = "transfer.part"
_PREFIX = "gam-transfer-fixture-"
MAX_CHECKPOINT_CHUNKS = 128
_MAX_BYTES = 8 * 1024 * 1024
_SCHEMA = """
CREATE TABLE checkpoint_identity (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    identity_json TEXT NOT NULL
);
CREATE TABLE checkpoint_history (
    revision INTEGER PRIMARY KEY CHECK(revision>0),
    payload_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
"""


def _dev(value):
    if value is not True:
        raise PermissionError("Explicit development-only checkpoint opt-in required.")


def _directory_id(path):
    p = _ordinary_path(path)
    info = p.stat()
    if not p.is_dir() or not info.st_ino:
        raise ValueError("Exact ordinary transfer fixture directory required.")
    return info.st_dev, info.st_ino


def _identity_pair(value):
    if (type(value) is not tuple or len(value) != 2
            or any(type(n) is not int or n < 0 for n in value) or not value[1]):
        raise ValueError("Exact ordinary file identity required.")
    return value


@dataclass(frozen=True)
class TransferCheckpointStore:
    path: Path
    file_identity: tuple[int, int]
    folder_identity: tuple[int, int]
    gate_store: WorkerGateStore
    source_id: str
    job_id: str
    source_size: int
    source_digest: str


def _identity(store):
    # Nested store descriptors include paths; serialize them explicitly.
    g = store.gate_store
    j = g.journal_store
    r = j.reservation_store
    return _json([str(store.path), store.file_identity, store.folder_identity,
                  str(g.path), g.gate_id, g.file_identity,
                  str(j.path), j.journal_id, j.file_identity,
                  str(r.path), r.store_id, r.scope, str(r.fixture_root),
                  r.file_identity, r.safety_floor_bytes,
                  store.source_id, store.job_id, store.source_size, store.source_digest])


@dataclass(frozen=True)
class TransferCheckpoint:
    revision: int
    ownership: AttemptOwnership
    output_identity: tuple[int, int] | None
    bytes_flushed: int
    recorded_at: str


@dataclass(frozen=True)
class PartialInspection:
    status: str
    checkpoint: TransferCheckpoint | None
    observed_bytes: int | None
    total_bytes: int


def _payload(event):
    return _json({"ownership": asdict(event.ownership),
                  "output_identity": event.output_identity,
                  "bytes_flushed": event.bytes_flushed})


def _decode(revision, raw, stamp):
    try:
        data = json.loads(raw)
        pair = data["output_identity"]
        if pair is not None:
            pair = _identity_pair(tuple(pair))
        event = TransferCheckpoint(revision, AttemptOwnership(**data["ownership"]),
                                   pair, data["bytes_flushed"], stamp)
        if (_payload(event) != raw or
                datetime.fromisoformat(stamp).utcoffset() != timezone.utc.utcoffset(None)):
            raise ValueError("Noncanonical checkpoint record.")
        return event
    except (TypeError, KeyError, ValueError, AttributeError, OverflowError) as exc:
        raise ValueError("Invalid stored transfer checkpoint.") from exc


def _retry_chain(job_history, store, previous_owner, next_owner=None):
    """Require the immediate reviewed retry of the last checkpointed attempt.

    The durable job journal has independently validated all ledger references.
    No skipping over another attempt, even one with no checkpoint, is allowed.
    Without next_owner, the expected tail ends at a fresh reserved job.
    """
    events = tuple(e for e in job_history if e.record.demand.job_id == store.job_id)
    starts = [i for i, e in enumerate(events)
              if e.action == "start" and e.record.attempt_id == previous_owner.attempt_id]
    if len(starts) != 1:
        raise ValueError("Exact previous checkpoint attempt required.")
    pos = starts[0]
    first = events[pos].record
    actions = ("stop", "ack_release", "retry", "bind")
    if next_owner is not None:
        actions += ("start",)
    tail = events[pos + 1:pos + 1 + len(actions)] if next_owner is not None else events[pos + 1:]
    if (tuple(e.action for e in tail) != actions
            or first.reservation_id != previous_owner.reservation_id
            or first.kind != "download"
            or tail[0].record.outcome not in ("failed", "interrupted")
            or tail[0].record.attempt_id != previous_owner.attempt_id
            or tail[-1].record.demand != first.demand
            or tail[-1].record.reservation_id == previous_owner.reservation_id):
        raise ValueError("Exact reviewed failed/interrupted retry with fresh reservation required.")
    fresh = tail[-1].record
    if next_owner is not None and (fresh.attempt_id != next_owner.attempt_id
            or fresh.reservation_id != next_owner.reservation_id
            or next_owner.job_id != store.job_id):
        raise ValueError("Fresh checkpoint attempt does not match the immediate retry.")
    return fresh


def _replay(history, store, job_history):
    if len(history) > MAX_CHECKPOINT_CHUNKS + 2:
        raise ValueError("Transfer checkpoint limit exceeded.")
    previous = None
    for index, event in enumerate(history, 1):
        owner = event.ownership
        if (event.revision != index or owner.job_id != store.job_id
                or type(event.bytes_flushed) is not int
                or not 0 <= event.bytes_flushed <= store.source_size):
            raise ValueError("Invalid checkpoint sequence or byte count.")
        _uuid(owner.attempt_id)
        _uuid(owner.reservation_id)
        if previous is None:
            if event.output_identity is not None or event.bytes_flushed != 0:
                raise ValueError("Checkpoint history must begin before output creation.")
            starts = [e.record for e in job_history if e.action == "start"
                      and e.record.attempt_id == owner.attempt_id]
            if (len(starts) != 1 or starts[0].kind != "download"
                    or starts[0].demand.job_id != owner.job_id
                    or starts[0].reservation_id != owner.reservation_id
                    or starts[0].demand.download.bytes_required is None
                    or starts[0].demand.download.bytes_required < store.source_size):
                raise ValueError("Checkpoint attempt does not match durable job history.")
        else:
            if event.output_identity is None:
                raise ValueError("Checkpoint output identity changed.")
            if owner != previous.ownership:
                if (previous.output_identity is None
                        or event.output_identity != previous.output_identity
                        or event.bytes_flushed != previous.bytes_flushed
                        or previous.bytes_flushed >= store.source_size):
                    raise ValueError("Retry must bind the exact existing partial checkpoint.")
                _retry_chain(job_history, store, previous.ownership, owner)
            elif previous.output_identity is None:
                if event.bytes_flushed != 0:
                    raise ValueError("Output identity must be recorded before writing.")
            elif (event.output_identity != previous.output_identity
                  or event.bytes_flushed <= previous.bytes_flushed):
                raise ValueError("Checkpoint file identity or monotonic byte count changed.")
        previous = event
    return previous


class PersistentTransferCheckpoints:
    def __init__(self):
        raise TypeError("Use explicit create() or open().")

    @classmethod
    def create(cls, gate, folder, source_id, job_id, payload, *, development_mode=False):
        _dev(development_mode)
        if type(gate) is not CooperativeWorkerGate:
            raise ValueError("Exact cooperative worker gate required.")
        gate._check()
        if (type(payload) is not bytes or not 0 < len(payload) <= _MAX_BYTES
                or type(job_id) is not str or not job_id or job_id != job_id.strip()
                or any(ord(c) < 32 for c in job_id)):
            raise ValueError("Exact bounded synthetic source and job required.")
        _uuid(source_id)
        if (not isinstance(folder, Path) or folder.parent != gate.store.path.parent
                or not folder.name.startswith(_PREFIX)):
            raise ValueError("Exact transfer fixture directory required.")
        folder_id = _directory_id(folder)
        path = folder / _DB
        with path.open("xb"):
            pass
        store = TransferCheckpointStore(path, _file_id(path), folder_id, gate.store,
                                        source_id, job_id, len(payload), sha256(payload).hexdigest())
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.executescript(_SCHEMA)
            db.execute(f"PRAGMA application_id={_APP_ID}")
            db.execute("PRAGMA user_version=1")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("INSERT INTO checkpoint_identity VALUES (1,?)", (_identity(store),))
        return cls.open(store, gate, payload, development_mode=True)

    @classmethod
    def open(cls, store, gate, payload, *, development_mode=False):
        _dev(development_mode)
        if (type(store) is not TransferCheckpointStore or type(gate) is not CooperativeWorkerGate
                or store.gate_store != gate.store or type(payload) is not bytes
                or not 0 < len(payload) <= _MAX_BYTES
                or store.source_size != len(payload)
                or store.source_digest != sha256(payload).hexdigest()):
            raise ValueError("Exact checkpoint store, gate and immutable source required.")
        _uuid(store.source_id)
        self = cls.__new__(cls)
        self.store, self._gate, self._source = store, gate, payload
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript(_SCHEMA)
            self._schema = _schema_rows(db)
        self.history()
        return self

    @classmethod
    def reopen_attempt(cls, gate, folder, job_id, attempt_id, payload, *,
                       development_mode=False):
        """Reconstruct a lost descriptor from an explicitly selected fixture.

        The expected job/attempt comes from the durable job journal, and the
        caller supplies the exact synthetic source again. Never search other
        directories, adopt an unbound sidecar, or infer permission to resume.
        """
        _dev(development_mode)
        if type(gate) is not CooperativeWorkerGate:
            raise ValueError("Exact cooperative worker gate required.")
        if (type(job_id) is not str or not job_id or job_id != job_id.strip()
                or any(ord(c) < 32 for c in job_id)
                or type(payload) is not bytes or not 0 < len(payload) <= _MAX_BYTES):
            raise ValueError("Exact bounded synthetic source and job required.")
        _uuid(attempt_id)
        with gate.hold():
            if (not isinstance(folder, Path) or folder.parent != gate.store.path.parent
                    or not folder.name.startswith(_PREFIX)):
                raise ValueError("Exact selected transfer fixture directory required.")
            folder_id = _directory_id(folder)
            path = folder / _DB
            identity = _file_id(path)
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                db.execute("PRAGMA query_only=ON")
                if (db.execute("PRAGMA application_id").fetchone() != (_APP_ID,)
                        or db.execute("PRAGMA user_version").fetchone() != (1,)):
                    raise ValueError("Unrecognized checkpoint database format.")
                rows = db.execute(
                    "SELECT singleton,identity_json FROM checkpoint_identity LIMIT 2").fetchall()
                if len(rows) != 1 or rows[0][0] != 1:
                    raise ValueError("Invalid persisted checkpoint identity.")
                try:
                    saved = json.loads(rows[0][1])
                    if type(saved) is not list or len(saved) != 19:
                        raise ValueError("Invalid checkpoint descriptor.")
                    source_id = _uuid(saved[15])
                except (TypeError, ValueError) as exc:
                    raise ValueError("Invalid persisted checkpoint descriptor.") from exc
            descriptor = TransferCheckpointStore(
                path, identity, folder_id, gate.store, source_id, job_id,
                len(payload), sha256(payload).hexdigest())
            # Use observed identities only to compare to the original persisted
            # descriptor. A copied/replaced DB or directory is not adopted.
            if _identity(descriptor) != rows[0][1]:
                raise ValueError("Persisted checkpoint identity or source mismatch.")
            book = cls.open(descriptor, gate, payload, development_mode=True)
            history = book.history()
            if not history or history[-1].ownership.attempt_id != attempt_id:
                raise ValueError("Exact historical checkpoint attempt required.")
            return book

    @property
    def partial_path(self):
        return self.store.path.parent / _PART

    def _check(self):
        self._gate._check()
        s = self.store
        if (s.gate_store != self._gate.store or not isinstance(s.path, Path)
                or s.path.name != _DB or s.path.parent.parent != self._gate.store.path.parent
                or not s.path.parent.name.startswith(_PREFIX)
                or _directory_id(s.path.parent) != s.folder_identity
                or _file_id(s.path) != s.file_identity):
            raise ValueError("Checkpoint store or destination identity changed.")

    def _connect(self, *, write=False):
        self._check()
        db = sqlite3.connect(self.store.path.as_uri() + ("?mode=rw" if write else "?mode=ro"),
                             uri=True, timeout=10)
        try:
            if write:
                db.execute("PRAGMA synchronous=FULL")
            else:
                db.execute("PRAGMA query_only=ON")
            self._check()
            return db
        except Exception:
            db.close()
            raise

    def _read(self, db):
        if (db.execute("PRAGMA journal_mode").fetchone() != ("delete",)
                or db.execute("PRAGMA application_id").fetchone() != (_APP_ID,)
                or db.execute("PRAGMA user_version").fetchone() != (1,)
                or _schema_rows(db) != self._schema
                or db.execute("SELECT * FROM checkpoint_identity").fetchall() != [(1, _identity(self.store))]
                or db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]):
            raise ValueError("Checkpoint identity, format, schema or integrity mismatch.")
        # Bound even a malformed history before materializing its rows.
        history = tuple(_decode(*row) for row in db.execute(
            "SELECT revision,payload_json,recorded_at FROM checkpoint_history "
            "ORDER BY revision LIMIT ?", (MAX_CHECKPOINT_CHUNKS + 3,)))
        _replay(history, self.store, self._gate._journal.history())
        return history

    def history(self):
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            history = self._read(db)
            self._check()
            return history

    def _owned(self, session, owner):
        session._check()
        if (session._gate.store != self.store.gate_store
                or type(owner) is not AttemptOwnership or session._ownership is not owner
                or owner.job_id != self.store.job_id):
            raise ValueError("Exact live checkpoint attempt ownership required.")
        job = session._job(owner.job_id, owner.attempt_id, "started")
        if (job.reservation_id != owner.reservation_id or job.kind != "download"
                or job.demand.download.bytes_required is None
                or job.demand.download.bytes_required < self.store.source_size
                or not any(c.reservation_id == owner.reservation_id and c.demand == job.demand
                           for c in session._gate._reservations.outstanding)):
            raise ValueError("Exact outstanding checkpoint reservation required.")

    def _backup(self, history):
        fd, name = mkstemp(prefix="pre_checkpoint.", suffix=".sqlite3", dir=self.store.path.parent)
        os.close(fd)
        path = Path(name)
        with closing(self._connect()) as source, closing(sqlite3.connect(path)) as target:
            source.backup(target)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as check:
            check.execute("PRAGMA query_only=ON")
            if self._read(check) != history:
                raise ValueError("Checkpoint backup does not match reviewed history.")
        return path

    def _append(self, session, owner, identity, written, *, stream=None):
        self._owned(session, owner)
        if identity is not None:
            _identity_pair(identity)
        if (identity is None) != (stream is None):
            raise ValueError("Checkpoint output identity requires its open file handle.")
        with closing(self._connect(write=True)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                history = self._read(db)
                event = TransferCheckpoint(len(history) + 1, owner, identity, written, _now())
                proposed = (*history, event)
                _replay(proposed, self.store, self._gate._journal.history())
                if stream is not None:
                    self._check_stream(stream, identity, written)
                    os.fsync(stream.fileno())
                    self._check_stream(stream, identity, written)
                self._backup(history)
                db.execute("INSERT INTO checkpoint_history VALUES (?,?,?)",
                           (event.revision, _payload(event), event.recorded_at))
                if self._read(db) != proposed:
                    raise ValueError("Unexpected checkpoint history after insert.")
                self._owned(session, owner)
                self._check()
                if stream is not None:
                    self._check_stream(stream, identity, written)
                db.commit()
                return event
            except Exception:
                db.rollback()
                raise

    def _check_stream(self, stream, identity, written):
        self._check()
        info = os.fstat(stream.fileno())
        if ((info.st_dev, info.st_ino) != identity
                or _file_id(self.partial_path) != identity or info.st_size != written):
            raise ValueError("Checkpoint output identity or byte count changed.")

    def begin(self, session, owner):
        if os.path.lexists(self.partial_path):
            raise FileExistsError("Existing partial output must be preserved.")
        return self._append(session, owner, None, 0)

    def record(self, session, owner, stream, written):
        info = os.fstat(stream.fileno())
        identity = _identity_pair((info.st_dev, info.st_ino))
        return self._append(session, owner, identity, written, stream=stream)

    def inspect(self):
        """Read-only bounded observation, never authority to resume or release."""
        with self._gate.hold() as session:
            return self._inspect_held(session)

    def _inspect_held(self, session):
        session._check()
        if session._gate is not self._gate:
            raise ValueError("Exact checkpoint inspection gate required.")
        history = self.history()
        last = history[-1] if history else None
        total = self.store.source_size
        def result(status, observed=None):
            return PartialInspection(status, last, observed, total)
        if not os.path.lexists(self.partial_path):
            if last is None:
                return result("no_attempt")
            return result("no_output" if last.output_identity is None else "missing_output")
        if last is None or last.output_identity is None:
            return result("uncheckpointed_output")
        try:
            identity = _file_id(self.partial_path)
            if identity != last.output_identity:
                return result("changed_output")
            size = self.partial_path.stat().st_size
            if size < last.bytes_flushed:
                return result("short_output", size)
            if size > last.bytes_flushed:
                return result("extra_output", size)
            with self.partial_path.open("rb") as stream:
                self._check_stream(stream, identity, size)
                data = stream.read(size + 1)
                self._check_stream(stream, identity, size)
            self._check()
            if _file_id(self.partial_path) != identity or self.partial_path.stat().st_size != size:
                return result("changed_output")
        except (OSError, ValueError):
            return result("unsafe_or_unavailable_output")
        if data != self._source[:size]:
            return result("content_mismatch", size)
        return result("validated_complete" if size == total else "validated_partial", size)
