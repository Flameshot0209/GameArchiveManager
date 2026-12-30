"""Durable cover cache bound to an explicitly selected application layout.

Reuse the versioned store format, image validation, compare-before-write and
verified backup machinery. Reopen captures the current device/file identity;
no absolute source-machine receipt is needed for a closed portable copy.
"""
from __future__ import annotations

from contextlib import closing
import sqlite3

from .persistent_artwork_cache import (
    ArtworkStore, PersistentArtworkCache, _APP_ID, _FORMAT, _FILENAME,
    _STORE_SCHEMA, _schema, _validate_content, _digest,
)
from .pipeline_archive import _check_path
from ..core.application_layout import ApplicationLayout


class ApplicationArtworkCache(PersistentArtworkCache):
    _storage_notice = "Only the application artwork store changes; a verified backup precedes a new assignment."

    @classmethod
    def open_layout(cls, layout, *, create=False):
        if type(layout) is not ApplicationLayout:
            raise TypeError("An opened application layout is required")
        # Check the persisted marker at open, not just a caller-built dataclass.
        actual = ApplicationLayout._open(layout.root, layout.mode, create=False)
        if actual != layout:
            raise ValueError("Application layout identity changed")
        path = _check_path(layout.artwork_directory() / _FILENAME)
        if not path.exists():
            if not create:
                raise FileNotFoundError("Initialize the application artwork store first")
            with path.open("xb"):
                pass
            with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db, db:
                db.execute("PRAGMA foreign_keys=ON")
                db.executescript(_STORE_SCHEMA)
                db.execute(f"PRAGMA application_id={_APP_ID}")
                db.execute(f"PRAGMA user_version={_FORMAT}")
                db.execute("INSERT INTO store_identity VALUES (1,?,?)",
                           (layout.layout_id, layout.layout_id))
        _check_path(path, file=True)
        self = cls.__new__(cls)
        self.store = ArtworkStore(path, layout.layout_id, layout.layout_id)
        self._library_path = layout.library_database()
        self._path = path
        info = path.stat()
        self._file_id = (info.st_dev, info.st_ino)
        self._schema = _schema()
        self._token = object()
        self._closed = False
        self.last_backup_path = None
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            self._verify_store(db)
            _validate_content(db)
        return self

    def _before_assignment(self, db):
        import shutil
        # Preserve each validated backup; do not exhaust the storage device.
        reserve = max(64 * 1024**2, self._path.stat().st_size * 2)
        if shutil.disk_usage(self._path.parent).free < reserve:
            raise ValueError("Insufficient space for artwork and its verified backup")
        return super()._before_assignment(db)

    def _ensure_open(self):
        _check_path(self._path, file=True)
        super()._ensure_open()

    def matches_assignment_identity(self, assignment, version):
        if super().matches_assignment_identity(assignment, version):
            return True
        from .artwork_rename_evidence import matches_confirmed_rename
        try:
            path = _check_path(self._library_path, file=True)
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                db.execute("BEGIN")
                return matches_confirmed_rename(db, assignment, version)
        except (OSError, ValueError, TypeError, sqlite3.Error):
            return False

    def verify_assignment(self, assignment):
        """Verify existing normalized bytes without constructing a GUI pixmap."""
        with closing(self._connect()) as db:
            row = db.execute("SELECT png FROM images WHERE digest=?",
                             (assignment.image_sha256,)).fetchone()
            if row is None or type(row[0]) is not bytes or _digest(row[0]) != assignment.image_sha256:
                raise ValueError("Existing artwork is missing or damaged")
        return True
