"""Retire only verified obsolete snapshots of an append-only artwork store."""
from contextlib import closing
from pathlib import Path
import re
import sqlite3

from ..core.portable_bootstrap import _checked_stat
from .persistent_artwork_cache import _APP_ID, _FORMAT, _schema, _validate_content

_NAME = re.compile(r"pre_assignment\.[A-Za-z0-9_-]{1,64}\.sqlite3")
BACKUP_INTERVAL = 25


def projection(db):
    return (tuple(db.execute("SELECT * FROM store_identity")),
            frozenset(r[0] for r in db.execute("SELECT digest FROM images")),
            frozenset(db.execute("SELECT * FROM assignments")))


def _fingerprint(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _inspect(path, current, schema, *, verify_bytes=False):
    path, info = _checked_stat(path, file=True)
    for suffix in ("-wal", "-shm", "-journal"):
        if path.with_name(path.name+suffix).exists() or path.with_name(path.name+suffix).is_symlink():
            raise ValueError("Snapshot has unreviewed SQLite sidecars")
    from .local_artwork_cache import _ArtworkCache
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro&immutable=1", uri=True)) as db:
        if (db.execute("PRAGMA application_id").fetchone()!=(_APP_ID,)
                or db.execute("PRAGMA user_version").fetchone()!=(_FORMAT,)
                or _ArtworkCache._schema_rows(db)!=schema):
            raise ValueError("Snapshot format differs")
        identity, images, assignments = projection(db)
        if identity!=current[0] or not images<=current[1] or not assignments<=current[2]:
            raise ValueError("Snapshot contains different identity or history")
        if verify_bytes:
            _validate_content(db)
    if _fingerprint(_checked_stat(path,file=True)[1])!=_fingerprint(info):
        raise ValueError("Snapshot changed during verification")
    return len(assignments), info


def retire_redundant_backups(path, db, *, keep=1):
    """Caller holds writer transaction/exclusive layout lease; preserve unknown evidence.

    The live database and retained snapshot must pass full validation. Every
    removed snapshot must be an exact subset of current append-only history,
    including verified image contents. Failure to inspect a file leaves it intact.
    """
    if keep!=1:
        raise ValueError("A verified recovery copy must be retained")
    path = Path(path)
    _validate_content(db)
    current, schema = projection(db), _schema()
    from .local_artwork_cache import _ArtworkCache
    if _ArtworkCache._schema_rows(db)!=schema:
        raise ValueError("Unexpected live artwork schema")
    candidates, retained = [], []
    for item in path.parent.iterdir():
        if not _NAME.fullmatch(item.name):
            continue
        try:
            count, info = _inspect(item, current, schema)
            candidates.append((count, info.st_mtime_ns, item, info))
        except (OSError, ValueError, sqlite3.Error):
            retained.append(item)
    candidates.sort(key=lambda r:(r[0],r[1],r[2].name), reverse=True)
    latest = None
    for count, _, item, info in candidates:
        try:
            _, checked = _inspect(item,current,schema,verify_bytes=True)
            if _fingerprint(checked)!=_fingerprint(info):
                raise ValueError("Snapshot changed")
            latest=(item,count)
            break
        except (OSError, ValueError, sqlite3.Error):
            retained.append(item)
    if latest is None:
        return None, 0, 0, tuple(retained)
    removed, reclaimed = 0, 0
    for count, _, item, info in candidates:
        if item==latest[0] or item in retained:
            continue
        try:
            _, checked = _inspect(item,current,schema,verify_bytes=True)
            if _fingerprint(checked)!=_fingerprint(info):
                raise ValueError("Snapshot changed")
            item.unlink()
            removed+=1
            reclaimed+=info.st_size
        except (OSError, ValueError, sqlite3.Error):
            retained.append(item)
    return latest, removed, reclaimed, tuple(retained)
