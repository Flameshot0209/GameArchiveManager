"""Opt-in development-only durable artwork sidecar.

No production path or application startup integration. A new store is created
in a unique directory under an explicitly supplied synthetic fixture root.
Reopen requires the exact store handle and separately supplied library namespace.
The namespace is a caller-managed identifier, not an inferred library UUID.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import mkdtemp, mkstemp
from uuid import uuid4
import os
import re
import sqlite3

from .local_artwork_cache import _ArtworkCache, _SCHEMA, _digest, _identity

from ..core.state_format import ARTWORK_APPLICATION_ID as _APP_ID
_FORMAT = 1
_FILENAME = "front_covers.sqlite3"
_PREFIX = "gam-artwork-fixture-"
_STORE_SCHEMA = _SCHEMA + """
CREATE TABLE store_identity (
    singleton INTEGER PRIMARY KEY CHECK(singleton = 1),
    store_id TEXT NOT NULL,
    library_namespace TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class ArtworkStore:
    path: Path
    store_id: str
    library_namespace: str


def _require_development(development_mode):
    if development_mode is not True:
        raise PermissionError("Durable artwork storage is development-only; explicit opt-in required.")


def _schema():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(_STORE_SCHEMA)
        return _ArtworkCache._schema_rows(db)


def _snapshot(db):
    return (
        tuple(db.execute("SELECT * FROM store_identity ORDER BY singleton")),
        tuple(db.execute("SELECT * FROM images ORDER BY digest")),
        tuple(db.execute("SELECT * FROM assignments ORDER BY version_id, revision")),
    )


def _validate_content(db):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise ValueError("Artwork store integrity check failed.")
    if db.execute("PRAGMA foreign_key_check").fetchall():
        raise ValueError("Artwork store foreign-key check failed.")
    for digest, png in db.execute("SELECT digest,png FROM images"):
        if type(png) is not bytes or _digest(png) != digest:
            raise ValueError("Artwork store contains a missing or damaged image.")
    previous = {}
    for vid, revision in db.execute("SELECT version_id,revision FROM assignments ORDER BY version_id,revision"):
        if revision != previous.get(vid, 0) + 1:
            raise ValueError("Artwork assignment history has a revision gap.")
        previous[vid] = revision


class PersistentArtworkCache(_ArtworkCache):
    """Reopenable isolated store; explicit backup before every new revision.

    Closing a handle leaves the store intact. No API deletes a store, adopts a
    preexisting library database, changes its namespace, or promotes to production.
    """

    _storage_notice = ("Only the explicitly opened development artwork sidecar changes; "
                       "a validated safety backup precedes each new assignment. "
                       "No library or archive writes.")

    @classmethod
    def create(cls, fixture_root, library_namespace, *, development_mode=False):
        _require_development(development_mode)
        namespace = _identity(library_namespace)
        root = Path(fixture_root)
        if not root.is_absolute() or not root.is_dir() or root.resolve() != root:
            raise ValueError("Choose an existing resolved synthetic fixture directory.")
        directory = Path(mkdtemp(prefix=_PREFIX, dir=root)).resolve()
        path = directory / _FILENAME
        store = ArtworkStore(path, uuid4().hex, namespace)
        # Exclusive creation in our unique directory; no adoption/overwrite.
        with path.open("xb"):
            pass
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.execute("PRAGMA foreign_keys=ON")
            db.executescript(_STORE_SCHEMA)
            db.execute(f"PRAGMA application_id={_APP_ID}")
            db.execute(f"PRAGMA user_version={_FORMAT}")
            db.execute("INSERT INTO store_identity VALUES (1,?,?)", (store.store_id, namespace))
        return cls.open(store, namespace, development_mode=True)

    @classmethod
    def open(cls, store, library_namespace, *, development_mode=False):
        _require_development(development_mode)
        if (type(store) is not ArtworkStore or not isinstance(store.path, Path)
                or not isinstance(store.store_id, str) or not re.fullmatch(r"[0-9a-f]{32}", store.store_id)
                or _identity(library_namespace) != store.library_namespace):
            raise ValueError("Exact artwork store and matching library namespace required.")
        path = store.path
        if (not path.is_absolute() or path.name != _FILENAME
                or not path.parent.name.startswith(_PREFIX)
                or not path.is_file() or path.is_symlink() or path.resolve() != path):
            raise ValueError("Invalid development artwork store path.")
        stat = path.stat()
        if stat.st_nlink != 1:
            raise ValueError("Artwork store must not be hard-linked.")
        self = cls.__new__(cls)
        self.store = store
        self._path = path
        self._file_id = (stat.st_dev, stat.st_ino)
        self._schema = _schema()
        self._token = object()
        self._closed = False
        self.last_backup_path = None
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            self._verify_store(db)
            _validate_content(db)
        return self

    def __init__(self):
        raise TypeError("Use explicit create() or open() for development artwork storage.")

    def _verify_store(self, db):
        if (db.execute("PRAGMA application_id").fetchone() != (_APP_ID,)
                or db.execute("PRAGMA user_version").fetchone() != (_FORMAT,)
                or db.execute("SELECT * FROM store_identity").fetchall()
                != [(1, self.store.store_id, self.store.library_namespace)]):
            raise ValueError("Artwork store identity or format does not match.")

    def _before_assignment(self, db):
        # The caller already holds BEGIN IMMEDIATE, and has made no changes.
        _validate_content(db)
        before = _snapshot(db)
        fd, filename = mkstemp(prefix="pre_assignment.", suffix=".sqlite3", dir=self._path.parent)
        os.close(fd)
        backup = Path(filename)
        try:
            with closing(self._connect()) as source, closing(sqlite3.connect(backup)) as target:
                source.backup(target)
            with closing(sqlite3.connect(backup.as_uri() + "?mode=ro", uri=True)) as check:
                check.execute("PRAGMA query_only=ON")
                if self._schema_rows(check) != self._schema:
                    raise ValueError("Artwork backup schema differs.")
                self._verify_store(check)
                _validate_content(check)
                if _snapshot(check) != before:
                    raise ValueError("Artwork backup does not match the reviewed state.")
        except Exception:
            # Only the unique newly created unsuccessful backup is removed.
            backup.unlink(missing_ok=True)
            raise
        self.last_backup_path = backup
        return before

    def _after_assignment(self, db, checkpoint, result, png):
        identity, images, assignments = checkpoint
        expected_images = dict(images)
        expected_images[result.image_sha256] = png
        v = result.version
        row = (v.version_id, result.revision, v.game_id, v.title, v.platform, v.edition,
               result.image_sha256, result.source_sha256, result.source_label, result.recorded_at)
        expected = (identity, tuple(sorted(expected_images.items())),
                    tuple(sorted((*assignments, row), key=lambda r: (r[0], r[1]))))
        self._verify_store(db)
        _validate_content(db)
        if self._schema_rows(db) != self._schema or _snapshot(db) != expected:
            raise ValueError("Artwork assignment changed unexpected store data.")
