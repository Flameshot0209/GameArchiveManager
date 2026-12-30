"""Explicit Standard user-data removal; never touches acquired game paths.

Only recognized application files are eligible. Staged downloads, unfamiliar
indices, damaged evidence, linked paths and live state halt data removal.
"""
from __future__ import annotations

from contextlib import closing
from hashlib import sha256
import json
import re
import sqlite3
from uuid import uuid4

from .application_layout import ApplicationLayout
from .portable_bootstrap import canonical, check_path, package_use_lock
from .package_maintenance import _digest

_SUBDIRS = {"library", "artwork", "queues", "staging", "logs"}
_TITLE_BACKUP = re.compile(r"title-backup-[0-9a-f]{32}")
_IMPORT_BACKUP = re.compile(r"import-backup-[0-9a-f]{32}")
_TITLE_FILE = re.compile(r"master_library\.pre_(transfer|merge|deletion|recovery|manual|edit)(\.[0-9a-f]{32})?\.sqlite3")
_ART_BACKUP = re.compile(r"pre_assignment\.[A-Za-z0-9_-]{1,64}\.sqlite3")
_PROFILE_KEYS = {"format", "destination", "release_rules", "releases", "artwork", "limits"}


def _sqlite(path, role, layout_id):
    from .state_format import QUEUE_APPLICATION_ID as QUEUE_ID, ARTWORK_APPLICATION_ID as ART_ID
    check_path(path, file=True)
    # No pending journals or WAL are accepted in the inventory. Read without
    # creating sidecars or performing schema migration/recovery.
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        if db.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError("Damaged application database; retained")
        if db.execute("PRAGMA user_version").fetchone() != (1,):
            raise ValueError("Unknown application database version")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if role == "library":
            required = {"games", "game_versions", "digital_records", "digital_events", "physical_copies"}
            if not required.issubset(tables) or db.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise ValueError("Not an intact application library")
            for table, columns in (("games", {"id", "title"}),
                                   ("game_versions", {"id", "game_id", "platform", "edition", "is_preferred"})):
                if {row[1] for row in db.execute(f"PRAGMA table_info({table})")} != columns:
                    raise ValueError("Unknown library schema")
        elif role == "artwork":
            if (db.execute("PRAGMA application_id").fetchone() != (ART_ID,)
                    or "store_identity" not in tables
                    or db.execute("SELECT * FROM store_identity").fetchall() != [(1, layout_id, layout_id)]):
                raise ValueError("Artwork cache belongs to another library")
        else:
            if (db.execute("PRAGMA application_id").fetchone() != (QUEUE_ID,)
                    or tables != {"pipeline_jobs"}
                    or db.execute("SELECT 1 FROM pipeline_jobs WHERE state='running' LIMIT 1").fetchone()):
                raise ValueError("Unknown or interrupted acquisition ledger; retained")


def _plan(layout, *, library_artwork_only=False):
    root = layout.root
    files = {}
    directories = set()
    def add(path, role=None):
        path = check_path(path, file=True)
        digest = _digest(path)
        if role:
            _sqlite(path, role, layout.layout_id)
        if _digest(path) != digest:
            raise ValueError("Application data changed during verification")
        files[path.relative_to(root).as_posix()] = digest

    add(root / "layout.json")
    for child in root.iterdir():
        name = child.name
        if name == "layout.json":
            continue
        if library_artwork_only and name not in ("library", "artwork"):
            continue
        if name == "sync-history":
            from .library_sync_journal import history_removal_entries
            expected_files, expected_dirs = history_removal_entries(layout)
            for directory in expected_dirs:
                directories.add(directory.relative_to(root).as_posix())
            for file, expected_digest in expected_files:
                add(file)
                if files[file.relative_to(root).as_posix()] != expected_digest:
                    raise ValueError("Sync recovery history changed during removal review")
            continue
        if name in ("managed-tools", "legacy-cleanup"):
            if name == "managed-tools":
                from ..library.managed_tools import removal_entries
            else:
                from ..library.legacy_cleanup import removal_entries
            expected_files, expected_dirs = removal_entries(layout)
            for directory in expected_dirs:
                directories.add(directory.relative_to(root).as_posix())
            for file, expected_digest in expected_files:
                add(file)
                if files[file.relative_to(root).as_posix()] != expected_digest:
                    raise ValueError("Managed application receipt or content changed; retained")
            continue
        if name == "tool-discovery.json":
            from .tool_discovery_record import read_record
            _, raw = read_record(layout)
            add(child)
            if raw is None or files[name] != sha256(raw).hexdigest():
                raise ValueError("Tool discovery record changed during removal review")
            continue
        if name == "acquisition-profile.json":
            check_path(child, file=True)
            if child.stat().st_size > 8 * 1024**2:
                raise ValueError("Unrecognized application profile")
            config = json.loads(child.read_text(encoding="utf-8"))
            if type(config) is not dict or set(config) not in (_PROFILE_KEYS, _PROFILE_KEYS | {"staging"}) or config["format"] != 1:
                raise ValueError("Unrecognized application profile")
            add(child)
            continue
        if name not in _SUBDIRS:
            raise ValueError("Unfamiliar data entry retained: " + name)
        check_path(child)
        directories.add(name)
        for path in child.iterdir():
            item = path.name
            if name == "library" and item == "master.sqlite3":
                add(path, "library")
            elif name == "library" and item == "sync-baselines.json":
                from .library_sync_baseline import read_baselines
                receipt = read_baselines(layout)
                add(path)
                if files[path.relative_to(root).as_posix()] != sha256(canonical(receipt)).hexdigest():
                    raise ValueError("Sync relationship changed during removal review")
            elif name == "library" and item == "title-editor-session.json":
                check_path(path, file=True)
                if path.stat().st_size > 2*1024**2:
                    raise ValueError("Unknown editor session receipt")
                receipt = json.loads(path.read_text(encoding="ascii"))
                if (type(receipt) is not dict or set(receipt) != {"format","layout_id","directory","baseline","published","operations"}
                        or receipt["format"] != 1 or receipt["layout_id"] != layout.layout_id
                        or not isinstance(receipt["directory"], str) or not _TITLE_BACKUP.fullmatch(receipt["directory"])):
                    raise ValueError("Unknown editor session receipt")
                add(path)
            elif name == "library" and (_TITLE_BACKUP.fullmatch(item) or _IMPORT_BACKUP.fullmatch(item)):
                check_path(path)
                directories.add(path.relative_to(root).as_posix())
                for backup in path.iterdir():
                    if (_TITLE_BACKUP.fullmatch(item) and
                            (_TITLE_FILE.fullmatch(backup.name) or backup.name == "application-session-baseline.sqlite3")
                            or _IMPORT_BACKUP.fullmatch(item) and backup.name == "master_library.pre_import.sqlite3"):
                        add(backup, "library")
                    else:
                        raise ValueError("Unfamiliar or incomplete library backup; retained")
            elif name == "artwork" and (item == "front_covers.sqlite3" or _ART_BACKUP.fullmatch(item)):
                add(path, "artwork")
            elif name == "queues" and item in ("artwork-retry.json", "artwork-retry.pending"):
                from ..library.artwork_retry_policy import read_marker
                if read_marker(path, layout.layout_id) is None:
                    raise ValueError("Artwork retry marker disappeared")
                add(path)
            elif name == "queues" and item in ("acquisition.sqlite3", "artwork.sqlite3"):
                add(path, "queue")
            elif name == "queues" and item in ("acquisition.sqlite3.stage-control.json", "artwork.sqlite3.stage-control.json"):
                check_path(path,file=True)
                if path.stat().st_size > 4096:
                    raise ValueError("Unexpected stage control file")
                control=json.loads(path.read_text(encoding="ascii"))
                if (type(control) is not dict or set(control) not in ({"format","paused"},{"format","paused","mode"}) or control["format"]!=1
                        or control.get("mode","parallel") not in ("auto","parallel","synchronized")
                        or type(control["paused"]) is not list
                        or not all(stage in {"download","extract","artwork"} for stage in control["paused"])
                        or len(set(control["paused"]))!=len(control["paused"])):
                    raise ValueError("Unknown stage control state")
                add(path)
            elif name == "queues" and item in ("acquisition.sqlite3.lock", "artwork.sqlite3.lock"):
                check_path(path, file=True)
                if path.stat().st_size != 1 or path.read_bytes() != b"0":
                    raise ValueError("Unexpected acquisition lock contents")
                # Check the existing OS lease; never create or mutate a ledger.
                with path.open("r+b", buffering=0) as lock:
                    import os
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                add(path)
            else:
                raise ValueError("Unknown data or staged archive must be retained: " + path.relative_to(root).as_posix())
    return files, directories


def remove_standard_data(parent, *, confirmed=False, confirm_data_loss=False):
    if confirmed is not True or confirm_data_loss is not True:
        raise PermissionError("Separately confirm permanent application-data removal")
    parent = check_path(parent)
    with package_use_lock(parent, state=True):
        layout = ApplicationLayout.standard(parent)
        root = layout.root
        files, dirs = _plan(layout)
        # Isolate the approved tree atomically so an interruption cannot leave
        # a partly removed library at the path used by a future installation.
        retired = parent / ("GAM-data-removal-" + uuid4().hex)
        root.rename(retired)
        for name, digest in sorted(files.items(), key=lambda row: row[0] == "layout.json"):
            path = retired / name
            if _digest(path) != digest:
                raise ValueError("Retired application file changed; retained for review")
            path.unlink()
        for name in sorted(dirs, key=lambda v: (v.count("/"), v), reverse=True):
            check_path(retired / name).rmdir()
        retired.rmdir()
