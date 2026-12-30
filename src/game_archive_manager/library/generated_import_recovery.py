"""Generated-only interrupted import evidence and isolated SQLite inspection.

The independent runtime-log anchor binds a generated run and exact receipt slot
identities. No original retained target, backup, journal, or spreadsheet is
opened as SQLite or modified by restart inspection. A pathname is not a lease.
"""
from contextlib import closing, contextmanager
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from uuid import uuid4

from ..core.runtime_owned_directory import RuntimeOwnedDirectory
from ..core.runtime_root import RuntimeRoot
from ..core.runtime_run import RuntimeFixtureRun, checked_run
from .generated_import_review import _read_exact, _LIMIT as _REVIEW_READ_LIMIT
from .pre_import_backup import BACKUP_FILENAME, PreImportBackup
from .persistent_drive_registry import _ordinary_path

TARGET = "import-target.sqlite3"
JOURNAL = TARGET + "-journal"
SLOTS = ("intent", "backup", "ready", "complete", "cleanup")
EMPTY = b"unwritten\n"
LIMIT = 65536
# Stable for version-2 anchors; never vary with a later read limit.
LOCK_OFFSET = 64 * 1024 * 1024
LOG_RE = re.compile(r"gam-import-recovery-([0-9a-f]{32})\.json\Z")
RESTORE_PREFIX = "gam-import-restore-"
RESTORE_RE = re.compile(r"gam-import-restore-([0-9a-f]{32})\.json\Z")
RESTORED = "restored-pre-import.sqlite3"
SHA_RE = re.compile(r"[0-9a-f]{64}\Z")
_SQLITE_JOURNAL_MAGIC = bytes.fromhex("d9d505f920a163d7")


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("ascii")


def _decode(raw):
    if not 0 < len(raw) <= LIMIT:
        raise ValueError("Recovery receipt exceeds bounds.")
    try:
        value = json.loads(raw)
        if type(value) is not dict or _encode(value) != raw:
            raise ValueError("Noncanonical generated recovery receipt.")
        return value
    except (UnicodeError, TypeError, RecursionError) as exc:
        raise ValueError("Invalid generated recovery receipt.") from exc


def _digest(raw):
    return sha256(raw).hexdigest()


def _identity(value):
    if (type(value) is not list or len(value) != 2 or
            any(type(v) is not int or v < 0 for v in value) or not value[1]):
        raise ValueError("Invalid generated recovery identity.")
    return tuple(value)


def _sha(value):
    if type(value) is not str or not SHA_RE.fullmatch(value):
        raise ValueError("Invalid generated recovery digest.")
    return value


def _name(value, prefix):
    if (type(value) is not str or not value.startswith(prefix) or not value
            or Path(value).name != value or "/" in value or "\\" in value or ":" in value):
        raise ValueError("Invalid generated recovery directory.")
    return value


def _checked_record(path, identity=None):
    if not 0 < path.lstat().st_size <= LIMIT:
        raise ValueError("Recovery receipt size changed.")
    raw, actual, digest = _read_exact(path, identity)
    if len(raw) > LIMIT:
        raise ValueError("Recovery receipt exceeds bounds.")
    return raw, actual, digest


def _write_existing(path, identity, expected, raw):
    """Preserve the allocated slot identity; partial writes are refused on restart."""
    if not 0 < len(raw) <= LIMIT or _checked_record(path, identity)[0] != expected:
        raise ValueError("Recovery receipt slot changed.")
    with path.open("rb+") as handle:
        info = os.fstat(handle.fileno())
        if (info.st_dev, info.st_ino) != identity or info.st_nlink != 1:
            raise ValueError("Recovery receipt slot identity changed.")
        handle.write(raw)
        handle.truncate()
        handle.flush()
        os.fsync(handle.fileno())
    if _checked_record(path, identity)[0] != raw:
        raise ValueError("Recovery receipt publication failed.")


def _write_new(path, raw):
    with path.open("xb") as handle:
        info = os.fstat(handle.fileno())
        identity = (info.st_dev, info.st_ino)
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    if _checked_record(path, identity)[0] != raw:
        raise ValueError("Recovery anchor publication failed.")
    return identity


@contextmanager
def _locked_anchor(runtime, path, *, create=False, expected_identity=None):
    """Nonblocking OS lock for cooperating import writers, cleanup and inspectors.

    Lock the exact existing anchor (or a newly exclusive-created one) without
    changing its bytes. Closing the handle, including process death, releases
    the lock. Unsupported filesystems fail closed. This is not protection from
    arbitrary external writers, path replacement, or older applications.
    """
    if (type(runtime) is not RuntimeRoot or not isinstance(path, Path)
            or path.parent != runtime.checked_path("logs") or not LOG_RE.fullmatch(path.name)):
        raise ValueError("Exact generated import anchor required for operation lock.")
    if not create:
        _ordinary_path(path)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Generated import lock anchor is not an ordinary single-link file.")
        observed = (info.st_dev, info.st_ino)
        if expected_identity is not None and expected_identity != observed:
            raise ValueError("Generated import lock anchor identity changed.")
        expected_identity = observed
    with path.open("xb+" if create else "rb+") as handle:
        info = os.fstat(handle.fileno())
        identity = (info.st_dev, info.st_ino)
        def verify():
            _ordinary_path(path)
            current = path.lstat()
            if (runtime.checked_path("logs") != path.parent
                    or not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                    or (current.st_dev, current.st_ino) != identity
                    or info.st_nlink != 1 or not identity[1]
                    or (expected_identity is not None and identity != expected_identity)):
                raise ValueError("Generated import lock anchor identity changed.")
        verify()
        try:
            if os.name == "nt":
                import msvcrt
                # Windows mandatory byte-range locking can reject a buffered
                # read whose requested length crosses the locked region, even
                # beyond EOF. Keep the byte beyond the full bounded read.
                if max(LIMIT, _REVIEW_READ_LIMIT) + 1 >= LOCK_OFFSET:
                    raise OSError("Receipt read bound overlaps the operation lock.")
                handle.seek(LOCK_OFFSET)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                handle.seek(0)
            elif os.name == "posix":
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                raise OSError("Unsupported lock platform.")
        except (OSError, ImportError) as exc:
            raise RuntimeError("Generated import operation is active or filesystem locking is unavailable; evidence retained.") from exc
        verify()
        yield handle, identity


def logical_digest_connection(db):
    """Exact logical fingerprint of the transaction's observable state."""
    if db.execute("PRAGMA integrity_check").fetchone() != ("ok",):
        raise ValueError("Generated import database integrity check failed.")
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("Generated import foreign key check failed.")
    digest = sha256()
    digest.update(str(db.execute("PRAGMA user_version").fetchone()).encode())
    for line in db.iterdump():
        digest.update(line.encode("utf-8"))
        digest.update(b"\n")
    return digest.hexdigest()


def logical_digest(path):
    PreImportBackup._validate(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        return logical_digest_connection(db)


class ImportRecoveryJournal:
    """Write only exact preallocated records, with an independent log anchor."""

    def __init__(self, scope, choices, *, approve_packages, cross_console, leases):
        # This is constructed by a confirmed generated import execution only.
        from .generated_import_execution import GeneratedImportExecution
        if type(scope) is not GeneratedImportExecution or scope._active_choices != choices:
            raise PermissionError("Exact active generated import required.")
        self.run = checked_run(scope.owned.run)
        self.owned = RuntimeOwnedDirectory.create(self.run, "gam-import-receipt-",
                                                  confirmed=True, development_mode=True)
        self.operation = uuid4().hex
        self.slots = {}
        self.records = {}
        for name in SLOTS:
            p, identity = self.owned.create_file(name + ".json")
            with p.open("rb+") as f:
                info = os.fstat(f.fileno())
                if (info.st_dev, info.st_ino) != identity or info.st_nlink != 1:
                    raise ValueError("Receipt slot identity changed during allocation.")
                f.write(EMPTY)
                f.flush()
                os.fsync(f.fileno())
            self.slots[name] = identity
            self.records[name] = EMPTY
        intent = {
            "version": 1, "operation": self.operation, "target_dir": scope.owned.path.name,
            "target_dir_id": list(scope.owned.identity), "target_id": list(scope._target_id),
            "target_sha256": scope._target_digest, "logical_before": scope._logical_before,
            "source_path": str(scope.original_source), "source_sha256": scope.plan.source_sha256,
            "approval_sha256": _digest(_encode({"plan": scope.plan.as_dict(),
                                                "choices": [asdict(d) for d in choices],
                                                "packages": approve_packages, "cross_console": cross_console})),
            "slots": {n: list(i) for n, i in self.slots.items()},
        }
        raw = _encode(intent)
        path = self.owned.checked_file("intent.json", self.slots["intent"])
        _write_existing(path, self.slots["intent"], EMPTY, raw)
        self.records["intent"] = raw
        self.intent_sha256 = _digest(raw)
        logs = self.run.runtime.checked_path("logs")
        self.seal_path = logs / ("gam-import-recovery-" + self.operation + ".seal.json")
        self.seal = self._seal_bytes()
        self.seal_id = _write_new(self.seal_path, self.seal)
        anchor = {"version": 2, "operation": self.operation, "run": self.run.receipt(),
                  "receipt_dir": self.owned.path.name, "receipt_dir_id": list(self.owned.identity),
                  "intent_id": list(self.slots["intent"]), "intent_sha256": self.intent_sha256,
                  "seal_id": list(self.seal_id)}
        self.anchor = _encode(anchor)
        self.anchor_path = logs / ("gam-import-recovery-" + self.operation + ".json")
        # Acquire before publishing a valid anchor. An observer of an empty
        # or incomplete anchor cannot proceed while this writer owns it.
        self._lease, self.anchor_id = leases.enter_context(
            _locked_anchor(self.run.runtime, self.anchor_path, create=True))
        self._lease.write(self.anchor)
        self._lease.flush()
        os.fsync(self._lease.fileno())
        self.check()
        print(f"GENERATED_IMPORT_RECOVERY_ANCHOR={self.anchor_path}", flush=True)
        print(f"GENERATED_IMPORT_RECOVERY_SHA256={_digest(self.anchor)}", flush=True)

    def _seal_bytes(self):
        return _encode({"version": 1, "operation": self.operation,
                        "intent_sha256": self.intent_sha256,
                        "slots": {name: _digest(raw) for name, raw in self.records.items()}})

    @contextmanager
    def cleanup_lease(self):
        with _locked_anchor(self.run.runtime, self.anchor_path,
                            expected_identity=self.anchor_id) as (handle, _):
            self._lease = handle
            self.check()
            yield

    def check(self):
        if self._lease.closed:
            raise RuntimeError("Generated import operation lock is not held.")
        directory = self.owned.checked_directory()
        if self.anchor_path.parent != self.run.runtime.checked_path("logs"):
            raise ValueError("Generated recovery log placement changed.")
        if (_checked_record(self.anchor_path, self.anchor_id)[0] != self.anchor
                or self.seal_path.parent != self.run.runtime.checked_path("logs")
                or _checked_record(self.seal_path, self.seal_id)[0] != self.seal):
            raise ValueError("Independent generated import anchor or phase seal changed.")
        if set(directory.iterdir()) != {directory / (n + ".json") for n in self.slots}:
            raise ValueError("Unfamiliar generated recovery receipt evidence.")
        for name, identity in self.slots.items():
            path = self.owned.checked_file(name + ".json", identity)
            if _checked_record(path, identity)[0] != self.records[name]:
                raise ValueError("Generated recovery receipt changed.")

    def _publish(self, name, fields):
        self.check()
        if name == "intent" or self.records[name] != EMPTY:
            raise ValueError("Generated recovery receipt already published.")
        raw = _encode({"version": 1, "operation": self.operation, "phase": name,
                       "intent_sha256": self.intent_sha256, **fields})
        path = self.owned.checked_file(name + ".json", self.slots[name])
        _write_existing(path, self.slots[name], EMPTY, raw)
        self.records[name] = raw
        # A crash between slot publication and seal publication deliberately
        # leaves inconsistent evidence: restart must refuse, not guess.
        new_seal = self._seal_bytes()
        _write_existing(self.seal_path, self.seal_id, self.seal, new_seal)
        self.seal = new_seal
        self.check()

    def backup(self, identity, digest):
        self._publish("backup", {"file_id": list(identity), "file_sha256": digest})

    def ready(self, db):
        if self.records["backup"] == EMPTY:
            raise ValueError("No sealed pre-import backup.")
        self._publish("ready", {"backup_receipt_sha256": _digest(self.records["backup"]),
                                "logical_after": logical_digest_connection(db)})

    def complete(self, target, target_id, *, no_op):
        after = logical_digest(target)
        if no_op:
            if (self.records["backup"] != EMPTY or self.records["ready"] != EMPTY or
                    after != _decode(self.records["intent"])["logical_before"]):
                raise ValueError("Unexpected generated no-op evidence.")
        elif (self.records["ready"] == EMPTY or after != _decode(self.records["ready"])["logical_after"]):
            raise ValueError("Committed generated target differs from prepared result.")
        self._publish("complete", {
            "no_op": no_op, "ready_receipt_sha256": None if no_op else _digest(self.records["ready"]),
            "logical_after": after, "target_sha256": _read_exact(target, target_id)[2],
        })

    def begin_cleanup(self):
        if self.records["complete"] == EMPTY:
            raise ValueError("Cannot clean incomplete generated import evidence.")
        self._publish("cleanup", {"complete_receipt_sha256": _digest(self.records["complete"])})

    def finish_cleanup(self):
        self.check()
        for name, identity in tuple(self.slots.items()):
            self.check()
            self.owned.checked_file(name + ".json", identity).unlink()
            del self.slots[name]
        self.owned.checked_directory().rmdir()
        if (_checked_record(self.anchor_path, self.anchor_id)[0] != self.anchor or
                self.anchor_path.parent != self.run.runtime.checked_path("logs")):
            raise ValueError("Independent recovery anchor changed during cleanup.")
        if (_checked_record(self.seal_path, self.seal_id)[0] != self.seal or
                self.seal_path.parent != self.run.runtime.checked_path("logs")):
            raise ValueError("Independent recovery phase seal changed during cleanup.")
        self.seal_path.unlink()

    def remove_anchor_after_cleanup(self):
        # Windows cannot necessarily unlink an open locked file. At this point
        # the receipt directory and seal are already gone; any inspector that
        # acquires after release must refuse the now incomplete evidence.
        if (not self._lease.closed or self.owned.path.exists() or self.seal_path.exists()
                or self.anchor_path.parent != self.run.runtime.checked_path("logs")
                or _checked_record(self.anchor_path, self.anchor_id)[0] != self.anchor):
            raise ValueError("Generated recovery anchor cannot be removed safely.")
        self.anchor_path.unlink()


def _read_evidence(runtime, anchor_path, anchor_identity):
    if type(runtime) is not RuntimeRoot or not isinstance(anchor_path, Path):
        raise ValueError("Exact generated runtime and independent anchor path required.")
    if anchor_path.parent != runtime.checked_path("logs") or not LOG_RE.fullmatch(anchor_path.name):
        raise ValueError("Choose an independent generated import anchor from this runtime's logs.")
    anchor_raw, anchor_id, _ = _checked_record(anchor_path, anchor_identity)
    a = _decode(anchor_raw)
    if a.get("version") == 1:
        raise ValueError("Legacy receipt predates operation locking; retain for manual review.")
    if (set(a) != {"version", "operation", "run", "receipt_dir", "receipt_dir_id",
                   "intent_id", "intent_sha256", "seal_id"} or type(a["version"]) is not int
            or a["version"] != 2 or a["operation"] != LOG_RE.fullmatch(anchor_path.name)[1]):
        raise ValueError("Invalid independent generated import anchor.")
    run = RuntimeFixtureRun.reopen(a["run"], development_mode=True)
    if (run.runtime.root != runtime.root or run.runtime.runtime_id != runtime.runtime_id
            or run.runtime.config != runtime.config):
        raise ValueError("Recovery anchor belongs to another generated runtime.")
    receipt_dir = run.checked_directory() / _name(a["receipt_dir"], "gam-import-receipt-")
    owned = RuntimeOwnedDirectory(run, receipt_dir, "gam-import-receipt-", _identity(a["receipt_dir_id"]))
    intent_path = owned.checked_file("intent.json", _identity(a["intent_id"]))
    raw, _, digest = _checked_record(intent_path, _identity(a["intent_id"]))
    if digest != _sha(a["intent_sha256"]):
        raise ValueError("Independent generated import intent changed.")
    i = _decode(raw)
    if (set(i) != {"version", "operation", "target_dir", "target_dir_id", "target_id", "target_sha256",
                   "logical_before", "source_path", "source_sha256", "approval_sha256", "slots"}
            or type(i["version"]) is not int or i["version"] != 1 or i["operation"] != a["operation"]
            or type(i["source_path"]) is not str or not i["source_path"]
            or type(i["slots"]) is not dict or set(i["slots"]) != set(SLOTS)
            or _identity(i["slots"]["intent"]) != _identity(a["intent_id"])):
        raise ValueError("Invalid generated import intent.")
    for key in ("target_sha256", "logical_before", "source_sha256", "approval_sha256"):
        _sha(i[key])
    if set(owned.checked_directory().iterdir()) != {receipt_dir / (n + ".json") for n in SLOTS}:
        raise ValueError("Unexpected or incomplete recovery receipt slots.")
    records = {}
    for n in SLOTS:
        identity = _identity(i["slots"][n])
        records[n] = _checked_record(owned.checked_file(n + ".json", identity), identity)[0]
    seal_path = runtime.checked_path("logs") / ("gam-import-recovery-" + a["operation"] + ".seal.json")
    seal_raw, seal_id, _ = _checked_record(seal_path, _identity(a["seal_id"]))
    expected_seal = _encode({"version": 1, "operation": a["operation"],
                             "intent_sha256": digest,
                             "slots": {name: _digest(value) for name, value in records.items()}})
    if seal_raw != expected_seal:
        raise ValueError("Independent recovery phase seal does not match the retained records.")
    phases = {}
    fields = {
        "backup": {"file_id", "file_sha256"},
        "ready": {"backup_receipt_sha256", "logical_after"},
        "complete": {"no_op", "ready_receipt_sha256", "logical_after", "target_sha256"},
        "cleanup": {"complete_receipt_sha256"},
    }
    for n in SLOTS[1:]:
        if records[n] == EMPTY:
            phases[n] = None
        else:
            phase = _decode(records[n])
            if (set(phase) != {"version", "operation", "phase", "intent_sha256"} | fields[n]
                    or type(phase["version"]) is not int or phase["version"] != 1
                    or phase["operation"] != a["operation"] or phase["phase"] != n
                    or phase["intent_sha256"] != digest):
                raise ValueError("Invalid generated import phase receipt.")
            phases[n] = phase
    b, r, c, cl = (phases[n] for n in SLOTS[1:])
    if b:
        _identity(b["file_id"])
        _sha(b["file_sha256"])
    if r and (not b or r["backup_receipt_sha256"] != _digest(records["backup"])):
        raise ValueError("Prepared result has no exact backup receipt.")
    if r:
        _sha(r["logical_after"])
    if c:
        _sha(c["target_sha256"])
        _sha(c["logical_after"])
        if type(c["no_op"]) is not bool:
            raise ValueError("Invalid completion no-op flag.")
        if c["no_op"]:
            if b or r or c["ready_receipt_sha256"] is not None or c["logical_after"] != i["logical_before"]:
                raise ValueError("Invalid no-op completion receipt.")
        elif (not r or c["ready_receipt_sha256"] != _digest(records["ready"])
                or c["logical_after"] != r["logical_after"]):
            raise ValueError("Completion has no exact prepared result.")
    if cl and (not c or cl["complete_receipt_sha256"] != _digest(records["complete"])):
        raise ValueError("Cleanup has no exact completion receipt.")
    target_dir = run.checked_directory() / _name(i["target_dir"], "gam-import-execution-")
    target_owned = RuntimeOwnedDirectory(run, target_dir, "gam-import-execution-", _identity(i["target_dir_id"]))
    _identity(i["target_id"])
    if _checked_record(anchor_path, anchor_id)[0] != anchor_raw or records["intent"] != raw:
        raise ValueError("Independent generated recovery anchor or intent changed.")
    return run, target_owned, i, phases, anchor_raw, anchor_id, records, seal_raw, seal_id


def _read_artifacts(owned, intent, phases):
    directory = owned.checked_directory()
    paths = set(directory.iterdir())
    expected = {directory / TARGET}
    if phases["backup"]:
        expected.add(directory / BACKUP_FILENAME)
    journal = directory / JOURNAL
    if journal in paths:
        if not phases["backup"]:
            raise ValueError("Unsealed backup or rollback journal; retain evidence.")
        expected.add(journal)
    if paths != expected:
        raise ValueError("Unfamiliar or unsealed generated import evidence; retain it unchanged.")
    target = owned.checked_file(TARGET, _identity(intent["target_id"]))
    artifacts = {TARGET: _read_exact(target, _identity(intent["target_id"]))}
    if not phases["backup"] and artifacts[TARGET][2] != intent["target_sha256"]:
        raise ValueError("Target changed before a sealed pre-import backup; retain evidence.")
    if phases["backup"]:
        b = phases["backup"]
        path = owned.checked_file(BACKUP_FILENAME, _identity(b["file_id"]))
        artifacts[BACKUP_FILENAME] = _read_exact(path, _identity(b["file_id"]))
        if artifacts[BACKUP_FILENAME][2] != b["file_sha256"]:
            raise ValueError("Original retained pre-import backup changed.")
    if journal in paths:
        info = journal.lstat()
        jid = (info.st_dev, info.st_ino)
        artifacts[JOURNAL] = _read_exact(owned.checked_file(JOURNAL, jid), jid)
        # Refuse a possible multi-database super-journal reference. This pilot
        # uses one DELETE-mode database only; no external journal path is valid.
        if artifacts[JOURNAL][0].endswith(_SQLITE_JOURNAL_MAGIC):
            raise ValueError("Unexpected rollback journal trailer; retain evidence.")
    return artifacts


def _copy(owned, name, raw):
    path, identity = owned.create_file(name)
    with path.open("rb+") as f:
        info = os.fstat(f.fileno())
        if (info.st_dev, info.st_ino) != identity or info.st_nlink != 1:
            raise ValueError("Recovery inspection copy changed.")
        f.write(raw)
        f.flush()
        os.fsync(f.fileno())
    if _read_exact(owned.checked_file(name, identity), identity)[0] != raw:
        raise ValueError("Recovery inspection copy bytes differ.")
    return path, identity


def _evidence_signature(evidence):
    run, owned, *rest = evidence
    return (run.receipt(), owned.path, owned.identity, *rest)


def _restore_fingerprint(evidence, artifacts, status):
    run, owned, intent, phases, anchor_raw, anchor_id, records, seal_raw, seal_id = evidence
    if status not in ("committed", "pre_import_state") or not phases["backup"] or phases["cleanup"]:
        return None
    return _digest(_encode({
        "run": run.receipt(), "directory": str(owned.path), "directory_id": list(owned.identity),
        "anchor_id": list(anchor_id), "anchor_sha256": _digest(anchor_raw),
        "seal_id": list(seal_id), "seal_sha256": _digest(seal_raw),
        "records": {name: _digest(raw) for name, raw in records.items()},
        "artifacts": {name: {"id": list(identity), "sha256": digest}
                      for name, (_, identity, digest) in artifacts.items()},
        "status": status,
    }))


def inspect_interrupted_import(runtime, anchor_path, *, development_mode=False, confirmed=False, writes_stopped=False, resource_gate=None):
    """Classify an explicit stopped generated import using only independent copies."""
    if development_mode is not True or confirmed is not True or writes_stopped is not True:
        raise PermissionError("Explicit generated inspection and stopped-write confirmation required.")
    from ..core.runtime_workload_gate import optional_workload_admission
    with optional_workload_admission(runtime, resource_gate, "recovery",
                                     development_mode=True, confirmed=True):
        with _locked_anchor(runtime, anchor_path) as (_, identity):
            return _inspect_locked(runtime, anchor_path, identity, resource_gate=resource_gate)


def _inspect_locked(runtime, anchor_path, identity, *, resource_gate=None):
    initial = _read_evidence(runtime, anchor_path, identity)
    run, original, intent, phases, *_ = initial
    run.require_workload_gate(resource_gate)
    if phases["cleanup"]:
        # Target may have been removed after durable cleanup intent. Never
        # infer rollback or recreate a missing target.
        return {"status": "cleanup_started", "operation": intent["operation"],
                "original_directory": str(original.path), "journal_present": None,
                "inspection_copy": None, "backup_restore_evidence_sha256": None}
    artifacts = _read_artifacts(original, intent, phases)
    scratch = RuntimeOwnedDirectory.create(run, "gam-import-recovery-", confirmed=True, development_mode=True)
    ids = {}
    try:
        for name, (raw, _, _) in artifacts.items():
            path, ids[name] = _copy(scratch, name, raw)
        if _evidence_signature(_read_evidence(runtime, anchor_path, identity)) != _evidence_signature(initial) or _read_artifacts(original, intent, phases) != artifacts:
            raise ValueError("Generated import evidence changed during copy.")
        if phases["backup"] and logical_digest(scratch.file_path(BACKUP_FILENAME)) != intent["logical_before"]:
            raise ValueError("Retained backup does not match reviewed pre-import state.")
        target = scratch.checked_file(TARGET, ids[TARGET])
        # SQLite can write only the generated inspection copy during hot-journal recovery.
        with closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True, timeout=5)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA schema_version").fetchone()  # triggers hot-journal recovery on this copy
            db.execute("PRAGMA query_only=ON")
            observed = logical_digest_connection(db)
        if _evidence_signature(_read_evidence(runtime, anchor_path, identity)) != _evidence_signature(initial) or _read_artifacts(original, intent, phases) != artifacts:
            raise ValueError("Generated import evidence changed during inspection.")
        complete, ready = phases["complete"], phases["ready"]
        if complete and (artifacts[TARGET][2] != complete["target_sha256"] or
                         observed != complete["logical_after"] or JOURNAL in artifacts):
            status = "uncertain"
        elif complete and complete["no_op"]:
            status = "completed_no_op"
        elif ready and observed == ready["logical_after"] and observed != intent["logical_before"]:
            status = "committed"
        elif observed == intent["logical_before"]:
            status = "pre_import_state"
        else:
            status = "uncertain"
        # Do not retain a redundant successful inspection copy. If unfamiliar
        # sidecars remain or evidence is uncertain, keep all scratch evidence.
        remaining = set(scratch.checked_directory().iterdir())
        required = {scratch.file_path(n) for n in ids if n != JOURNAL}
        known = {scratch.file_path(n) for n in ids}
        retained = scratch.path
        if not required <= remaining <= known:
            status = "uncertain"
        if status != "uncertain":
            # A non-hot copied journal may remain after SQLite observation.
            # Delete only the exact allocated scratch files, never the source.
            for name in ids:
                if scratch.file_path(name) in remaining:
                    scratch.checked_file(name, ids[name])
            for name in ids:
                if scratch.file_path(name) in remaining:
                    scratch.checked_file(name, ids[name]).unlink()
            scratch.checked_directory().rmdir()
            retained = None
        return {"status": status, "operation": intent["operation"],
                "original_directory": str(original.path), "journal_present": JOURNAL in artifacts,
                "inspection_copy": None if retained is None else str(retained),
                "completion_receipt": complete is not None, "prepared_result": ready is not None,
                "backup_restore_evidence_sha256": _restore_fingerprint(initial, artifacts, status)}
    except BaseException as exc:
        print(f"Retained generated recovery inspection copy: {scratch.path}", flush=True)
        raise RuntimeError(f"Recovery inspection refused; evidence retained: {scratch.path}: {exc}") from exc


def restore_generated_import_backup(runtime, anchor_path, evidence_sha256, *,
                                    development_mode=False, confirmed=False, writes_stopped=False,
                                    resource_gate=None):
    """Create a separate verified pre-import database; never replace/adopt a target.

    Requires an exact previously inspected fingerprint, a new confirmation,
    and an operation lock. Incomplete output without a valid independent
    completion receipt is retained, not accepted. No production restore.
    """
    if development_mode is not True or confirmed is not True or writes_stopped is not True:
        raise PermissionError("Explicit generated backup copy and stopped-write confirmation required.")
    _sha(evidence_sha256)
    from ..core.runtime_workload_gate import optional_workload_admission
    with optional_workload_admission(runtime, resource_gate, "recovery",
                                     development_mode=True, confirmed=True):
        return _restore_generated_import_backup(runtime, anchor_path, evidence_sha256, resource_gate=resource_gate)


def _restore_generated_import_backup(runtime, anchor_path, evidence_sha256, *, resource_gate=None):
    with _locked_anchor(runtime, anchor_path) as (_, identity):
        report = _inspect_locked(runtime, anchor_path, identity, resource_gate=resource_gate)
        if report["backup_restore_evidence_sha256"] != evidence_sha256:
            raise ValueError("Retained evidence is ineligible or changed since inspection; review again.")
        evidence = _read_evidence(runtime, anchor_path, identity)
        run, original, intent, phases, anchor_raw, *_ = evidence
        artifacts = _read_artifacts(original, intent, phases)
        if _restore_fingerprint(evidence, artifacts, report["status"]) != evidence_sha256:
            raise ValueError("Retained evidence changed after inspection; review again.")
        backup = artifacts[BACKUP_FILENAME]
        owned = RuntimeOwnedDirectory.create(run, RESTORE_PREFIX, confirmed=True, development_mode=True)
        try:
            output, oid = _copy(owned, RESTORED, backup[0])
            if logical_digest(output) != intent["logical_before"]:
                raise ValueError("Restored copy does not match reviewed pre-import state.")
            if (_read_exact(owned.checked_file(RESTORED, oid), oid) != (backup[0], oid, backup[2])
                    or set(owned.checked_directory().iterdir()) != {output}
                    or _evidence_signature(_read_evidence(runtime, anchor_path, identity)) != _evidence_signature(evidence)
                    or _read_artifacts(original, intent, phases) != artifacts):
                raise ValueError("Restored copy or original evidence changed before completion.")
            operation = uuid4().hex
            receipt = {
                "version": 1, "operation": operation, "run": run.receipt(),
                "directory": owned.path.name, "directory_id": list(owned.identity),
                "file_id": list(oid), "size": len(backup[0]), "sha256": backup[2],
                "logical_before": intent["logical_before"], "source_operation": intent["operation"],
                "source_sha256": intent["source_sha256"], "anchor_sha256": _digest(anchor_raw),
                "inspection_status": report["status"], "evidence_sha256": evidence_sha256,
            }
            raw = _encode(receipt)
            if not 0 < len(raw) <= LIMIT:
                raise ValueError("Generated backup copy receipt exceeds bounds.")
            receipt_path = runtime.checked_path("logs") / (RESTORE_PREFIX + operation + ".json")
            rid = _write_new(receipt_path, raw)
            if (verify_generated_import_backup_copy(runtime, receipt_path) != receipt
                    or _checked_record(receipt_path, rid)[0] != raw):
                raise ValueError("Generated backup copy receipt failed verification.")
            return output, receipt_path
        except BaseException as exc:
            print(f"Retained incomplete generated backup copy: {owned.path}", flush=True)
            if not isinstance(exc, Exception):
                raise
            raise RuntimeError(f"Generated backup copy did not complete; evidence retained: {owned.path}: {exc}") from exc


def verify_generated_import_backup_copy(runtime, receipt_path):
    """Verify independent same-runtime completed-copy evidence without reopening originals.

    A valid receipt verifies byte identity, not authorization to adopt the
    database. It remains valid if the original import is subsequently cleaned.
    """
    if (type(runtime) is not RuntimeRoot or not isinstance(receipt_path, Path)
            or receipt_path.parent != runtime.checked_path("logs")
            or not RESTORE_RE.fullmatch(receipt_path.name)):
        raise ValueError("Exact same-runtime generated backup copy receipt required.")
    raw, rid, _ = _checked_record(receipt_path)
    value = _decode(raw)
    if (set(value) != {"version", "operation", "run", "directory", "directory_id", "file_id",
                      "size", "sha256", "logical_before", "source_operation", "source_sha256",
                      "anchor_sha256", "inspection_status", "evidence_sha256"}
            or type(value["version"]) is not int or value["version"] != 1
            or value["operation"] != RESTORE_RE.fullmatch(receipt_path.name)[1]
            or type(value["source_operation"]) is not str
            or not re.fullmatch(r"[0-9a-f]{32}", value["source_operation"])
            or value["inspection_status"] not in ("committed", "pre_import_state")
            or type(value["size"]) is not int or not 0 < value["size"] <= _REVIEW_READ_LIMIT):
        raise ValueError("Invalid generated backup copy receipt.")
    for key in ("sha256", "logical_before", "source_sha256", "anchor_sha256", "evidence_sha256"):
        _sha(value[key])
    run = RuntimeFixtureRun.reopen(value["run"], development_mode=True)
    if (run.runtime.root != runtime.root or run.runtime.runtime_id != runtime.runtime_id
            or run.runtime.config != runtime.config):
        raise ValueError("Backup copy receipt belongs to another generated runtime.")
    directory = run.checked_directory() / _name(value["directory"], RESTORE_PREFIX)
    owned = RuntimeOwnedDirectory(run, directory, RESTORE_PREFIX, _identity(value["directory_id"]))
    oid = _identity(value["file_id"])
    output = owned.checked_file(RESTORED, oid)
    if set(owned.checked_directory().iterdir()) != {output}:
        raise ValueError("Unexpected generated backup copy evidence.")
    data, _, digest = _read_exact(output, oid)
    if (len(data) != value["size"] or digest != value["sha256"]
            or _checked_record(receipt_path, rid)[0] != raw
            or _read_exact(owned.checked_file(RESTORED, oid), oid)[2] != digest
            or set(owned.checked_directory().iterdir()) != {output}):
        raise ValueError("Generated backup copy or receipt changed.")
    return value
