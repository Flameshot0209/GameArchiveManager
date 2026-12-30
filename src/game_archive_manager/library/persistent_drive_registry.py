"""Development-only durable history of known Windows volumes.

Only an explicitly created synthetic sidecar may be opened. A complete
observation may be previewed and confirmed; absence never removes a known
volume. Connection status is deliberately never stored. No OS enumeration,
archive access, file association, library writes or production activation.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from tempfile import mkdtemp, mkstemp
from uuid import uuid4

from .drive_identity import KnownVolume, VolumeSnapshot, reconcile_volumes

_APP_ID = 0x47414D44
_FORMAT = 1
_PREFIX = "gam-drive-fixture-"
_FILENAME = "known_volumes.sqlite3"
_SCHEMA = """
CREATE TABLE store_identity (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    store_id TEXT NOT NULL,
    scope TEXT NOT NULL
);
CREATE TABLE registry_revisions (
    revision INTEGER PRIMARY KEY CHECK(revision>=0),
    volumes_json TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class DriveRegistryStore:
    path: Path
    store_id: str
    scope: str


@dataclass(frozen=True)
class RegistryRevision:
    revision: int
    known_volumes: tuple[KnownVolume, ...]
    recorded_at: str


@dataclass(frozen=True)
class RegistrationPreview:
    previous: RegistryRevision
    proposed: tuple[KnownVolume, ...]
    observation: VolumeSnapshot
    _owner: object = field(repr=False)

    @property
    def changed(self):
        return self.previous.known_volumes != self.proposed


@dataclass(frozen=True)
class RegistrationResult:
    revision: RegistryRevision
    changed: bool
    backup_path: Path | None


def _require_dev(value):
    if value is not True:
        raise PermissionError("Explicit development-only registry opt-in required.")


def _scope(value):
    if (not isinstance(value, str) or not value or value != value.strip()
            or len(value) > 256 or any(ord(c) < 32 for c in value)):
        raise ValueError("An explicit nonempty machine/library scope is required.")
    return value


def _ordinary_path(path):
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("Registry requires a resolved, existing ordinary path.")
    for component in (path, *path.parents):
        info = component.lstat()
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0)
                & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)):
            raise ValueError("Registry path must not traverse a link or reparse point.")
    return path


def _schema_rows(db):
    return tuple(db.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master "
        "ORDER BY type,name"
    ))


def _expected_schema():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(_SCHEMA)
        return _schema_rows(db)


def _encode(volumes):
    return json.dumps(
        [[v.volume_id, list(v.last_roots), v.label] for v in volumes],
        ensure_ascii=True, separators=(",", ":"),
    )


def _decode(raw):
    try:
        items = json.loads(raw)
        if not isinstance(items, list):
            raise ValueError
        volumes = []
        for item in items:
            if not isinstance(item, list) or len(item) != 3 or not isinstance(item[1], list):
                raise ValueError
            volumes.append(KnownVolume(item[0], tuple(item[1]), item[2]))
        result = tuple(volumes)
        ids = [v.volume_id for v in result]
        if ids != sorted(set(ids)) or _encode(result) != raw:
            raise ValueError
        return result
    except (TypeError, ValueError, IndexError) as exc:
        raise ValueError("Invalid stored known-volume history.") from exc


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class PersistentDriveRegistry:
    """Reopenable, explicitly scoped synthetic store; no implicit writes.

    Scope is caller-managed, not an inferred machine fingerprint. Every changed
    revision requires confirmation of an exact preview and a validated backup.
    A historical volume may share an old letter with another historical volume.
    """

    def __init__(self):
        raise TypeError("Use explicit create() or open() for a development registry.")

    @classmethod
    def create(cls, fixture_root, scope, *, development_mode=False):
        _require_dev(development_mode)
        scope = _scope(scope)
        root = _ordinary_path(Path(fixture_root))
        if not root.is_dir():
            raise ValueError("Choose an existing synthetic fixture directory.")
        directory = Path(mkdtemp(prefix=_PREFIX, dir=root)).resolve(strict=True)
        path = directory / _FILENAME
        store = DriveRegistryStore(path, uuid4().hex, scope)
        with path.open("xb"):
            pass
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.executescript(_SCHEMA)
            db.execute(f"PRAGMA application_id={_APP_ID}")
            db.execute(f"PRAGMA user_version={_FORMAT}")
            db.execute("INSERT INTO store_identity VALUES (1,?,?)", (store.store_id, scope))
            db.execute("INSERT INTO registry_revisions VALUES (0,?,?)", (_encode(()), _now()))
        return cls.open(store, scope, development_mode=True)

    @classmethod
    def open(cls, store, scope, *, development_mode=False):
        _require_dev(development_mode)
        if (type(store) is not DriveRegistryStore or not isinstance(store.path, Path)
                or not isinstance(store.store_id, str)
                or not re.fullmatch(r"[0-9a-f]{32}", store.store_id)
                or _scope(scope) != store.scope):
            raise ValueError("Exact registry store and matching scope required.")
        path = _ordinary_path(store.path)
        if path.name != _FILENAME or not path.parent.name.startswith(_PREFIX) or not path.is_file():
            raise ValueError("Invalid development registry path.")
        info = path.stat()
        if info.st_nlink != 1:
            raise ValueError("Registry store must not be hard-linked.")
        self = cls.__new__(cls)
        self.store = store
        self._file_id = (info.st_dev, info.st_ino)
        self._schema = _expected_schema()
        self._token = object()
        self._closed = False
        self._issued_preview = None
        self.history()
        return self

    def close(self):
        self._issued_preview = None
        self._closed = True

    def _check_path(self):
        if self._closed:
            raise RuntimeError("Registry handle is closed.")
        info = _ordinary_path(self.store.path).stat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or (info.st_dev, info.st_ino) != self._file_id):
            raise ValueError("Registry file identity changed; reopen explicitly.")

    def _connect(self, *, write=False):
        self._check_path()
        db = sqlite3.connect(
            self.store.path.as_uri() + ("?mode=rw" if write else "?mode=ro"),
            uri=True, timeout=5,
        )
        try:
            if not write:
                db.execute("PRAGMA query_only=ON")
            self._check_path()
            return db
        except Exception:
            db.close()
            raise

    def _read(self, db):
        if (db.execute("PRAGMA application_id").fetchone() != (_APP_ID,)
                or db.execute("PRAGMA user_version").fetchone() != (_FORMAT,)
                or _schema_rows(db) != self._schema
                or db.execute("SELECT * FROM store_identity").fetchall()
                != [(1, self.store.store_id, self.store.scope)]):
            raise ValueError("Registry identity, format or schema does not match.")
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Registry integrity check failed.")
        revisions = []
        for revision, raw, stamp in db.execute(
                "SELECT revision,volumes_json,recorded_at FROM registry_revisions ORDER BY revision"):
            volumes = _decode(raw)
            try:
                time = datetime.fromisoformat(stamp)
                if time.utcoffset() != timezone.utc.utcoffset(None):
                    raise ValueError
            except (TypeError, ValueError) as exc:
                raise ValueError("Invalid registry revision timestamp.") from exc
            if revision != len(revisions) or (revision == 0 and volumes):
                raise ValueError("Invalid registry revision sequence.")
            if revisions:
                before = revisions[-1].known_volumes
                if (before == volumes or not {v.volume_id for v in before}
                        <= {v.volume_id for v in volumes}):
                    raise ValueError("Invalid known-volume revision transition.")
            revisions.append(RegistryRevision(revision, volumes, stamp))
        if not revisions:
            raise ValueError("Registry has no initial revision.")
        return tuple(revisions)

    def history(self):
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            return self._read(db)

    def latest(self):
        return self.history()[-1]

    def view(self, snapshot=None):
        """A reopened registry alone has no current connection evidence."""
        if snapshot is None:
            snapshot = VolumeSnapshot((), False)
        return reconcile_volumes(self.latest().known_volumes, snapshot)

    def _preview(self, previous, snapshot):
        if type(snapshot) is not VolumeSnapshot or not snapshot.complete:
            raise ValueError("Only complete volume observations can be registered.")
        proposed = reconcile_volumes(previous.known_volumes, snapshot).known_volumes
        return RegistrationPreview(previous, proposed, snapshot, self._token)

    def preview(self, snapshot):
        self._issued_preview = None
        self._issued_preview = self._preview(self.latest(), snapshot)
        return self._issued_preview

    def _backup(self, expected):
        fd, filename = mkstemp(prefix="pre_registration.", suffix=".sqlite3",
                               dir=self.store.path.parent)
        os.close(fd)
        path = Path(filename)
        # Keep failed backup artifacts for review; never remove an existing file.
        with closing(self._connect()) as source, closing(sqlite3.connect(path)) as target:
            source.backup(target)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as check:
            check.execute("PRAGMA query_only=ON")
            if self._read(check) != expected:
                raise ValueError("Registry backup does not match reviewed history.")
        return path

    def confirm(self, preview, *, confirmed=False):
        if confirmed is not True:
            raise PermissionError("Explicit confirmation of the registration preview required.")
        if (type(preview) is not RegistrationPreview or preview._owner is not self._token
                or preview is not self._issued_preview):
            raise ValueError("Preview is not the current issued review for this registry handle.")
        with closing(self._connect(write=True)) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                history = self._read(db)
                fresh = self._preview(history[-1], preview.observation)
                if fresh != preview:
                    raise ValueError("Registry preview is stale or changed; review again.")
                if not fresh.changed:
                    db.rollback()
                    self._issued_preview = None
                    return RegistrationResult(history[-1], False, None)
                backup = self._backup(history)
                saved = RegistryRevision(history[-1].revision + 1, fresh.proposed, _now())
                db.execute("INSERT INTO registry_revisions VALUES (?,?,?)",
                           (saved.revision, _encode(saved.known_volumes), saved.recorded_at))
                if self._read(db) != (*history, saved):
                    raise ValueError("Registry revision changed unexpected history.")
                self._check_path()
                db.commit()
                self._issued_preview = None
                return RegistrationResult(saved, True, backup)
            except Exception:
                db.rollback()
                raise
