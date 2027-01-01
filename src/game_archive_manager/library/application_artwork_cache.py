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
from .artwork_backup_retention import BACKUP_INTERVAL, projection, retire_redundant_backups, _fingerprint
from ..core.portable_bootstrap import _checked_stat
from ..core.application_layout import ApplicationLayout


class ApplicationArtworkCache(PersistentArtworkCache):
    _storage_notice = "Only the application artwork store changes; assignments are transactional; verified recovery snapshots are bounded."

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
        self._checkpoint_count = None
        self._checkpoint_fingerprint = None
        with closing(self._connect()) as db:
            db.execute("BEGIN")
            self._verify_store(db)
            _validate_content(db)
        return self

    def _refresh_recovery(self, db):
        latest, _, _, _ = retire_redundant_backups(self._path, db)
        self.last_backup_path, self._checkpoint_count = latest if latest else (None, None)
        self._checkpoint_fingerprint = (_fingerprint(_checked_stat(self.last_backup_path,file=True)[1])
                                        if self.last_backup_path is not None else None)

    def _before_assignment(self, db):
        import shutil
        # Existing revisions and image bytes are immutable. SQLite's write
        # transaction protects every assignment; a periodic verified complete
        # snapshot protects against store loss, without quadratic disk growth.
        _validate_content(db)
        before = projection(db)
        count = len(before[2])
        try:
            unchanged = (self.last_backup_path is not None and
                         _fingerprint(_checked_stat(self.last_backup_path,file=True)[1]) == self._checkpoint_fingerprint)
        except (OSError, ValueError):
            unchanged = False
        if not unchanged:
            self._refresh_recovery(db)
        due = self._checkpoint_count is None or count-self._checkpoint_count >= BACKUP_INTERVAL
        if due:
            reserve = max(64 * 1024**2, self._path.stat().st_size * 2)
            if shutil.disk_usage(self._path.parent).free < reserve:
                raise ValueError("Insufficient space for artwork and its verified recovery snapshot")
            # Existing verified snapshot is retained until the new copy passes
            # verification. The writer transaction still holds the database.
            super()._before_assignment(db)
            self._refresh_recovery(db)
            if self._checkpoint_count != count:
                raise ValueError("New artwork recovery snapshot could not be verified")
        return before

    def _after_assignment(self, db, checkpoint, result, png):
        identity, images, assignments = checkpoint
        v = result.version
        row = (v.version_id, result.revision, v.game_id, v.title, v.platform, v.edition,
               result.image_sha256, result.source_sha256, result.source_label, result.recorded_at)
        self._verify_store(db)
        _validate_content(db)
        if (self._schema_rows(db) != self._schema
                or projection(db) != (identity, images | {result.image_sha256}, assignments | {row})
                or db.execute("SELECT png FROM images WHERE digest=?", (result.image_sha256,)).fetchone() != (png,)):
            raise ValueError("Artwork assignment changed unexpected store data")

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
