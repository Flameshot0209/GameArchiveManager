"""Read-only historical verification provenance alongside scoped archive accounting.

Legacy digital records are version-scoped and do not contain a stable volume/file
identity. Even a matching path and size cannot establish current file integrity.
Package membership never promotes member verification to package verification.
No content reads, hashes, schema installation, writes or automatic activation.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
import re
import sqlite3

from .archive_matching import _id, _text
from .archive_match_catalog import _table
from .archive_path_evidence import _canonical_path
from .archive_storage_accounting import AccountedLocation, ArchiveAccounting, account_archive_storage
from .persistent_archive_associations import PersistentArchiveAssociations


@dataclass(frozen=True)
class HistoricalCheck:
    origin: str
    file_path: str | None
    size_bytes: int | None
    sha256: str | None
    hash_matched: int | None

    @property
    def kind(self):
        if self.origin == "imported":
            return "imported_assertion"
        return {None: "historical_digest", 1: "historical_expected_hash_match",
                0: "historical_expected_hash_mismatch"}[self.hash_matched]


@dataclass(frozen=True)
class VerificationRecord:
    check: HistoricalCheck
    verified_at: str | None
    archived_at: str | None


@dataclass(frozen=True)
class VerificationEvent:
    event_id: int
    recorded_at: str
    check: HistoricalCheck


@dataclass(frozen=True)
class VersionProvenance:
    version_id: str
    version_exists: bool
    record: VerificationRecord | None
    events: tuple[VerificationEvent, ...]
    consistency: str
    association: str  # historical record versus located metadata, never a hash comparison


@dataclass(frozen=True)
class LocationProvenance:
    archive: AccountedLocation
    versions: tuple[VersionProvenance, ...]


@dataclass(frozen=True)
class ArchiveVerificationProvenance:
    accounting: ArchiveAccounting
    records_available: bool
    events_available: bool
    locations: tuple[LocationProvenance, ...]

    @property
    def current_content_verified(self):
        # This report never performs a current content check.
        return False


def _stamp(value, *, optional=False):
    if optional and value is None:
        return
    if not isinstance(value, str):
        raise ValueError("Invalid verification timestamp.")
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is None:
            raise ValueError
    except ValueError as exc:
        raise ValueError("Invalid verification timestamp.") from exc


def _check(origin, path, size, digest, matched):
    if origin == "imported":
        if any(v is not None for v in (path, size, digest, matched)):
            raise ValueError("Imported verification contains unsupported file evidence.")
    elif origin == "application":
        _text(path, "historical verification path")
        if (type(size) is not int or size <= 0 or not isinstance(digest, str)
                or re.fullmatch("[0-9a-fA-F]{64}", digest) is None
                or (matched is not None and (type(matched) is not int or matched not in (0, 1)))):
            raise ValueError("Invalid historical file verification evidence.")
    else:
        raise ValueError("Unknown verification origin.")
    return HistoricalCheck(origin, path, size, digest, matched)


def _digital_table(db, name, fields, pk, required):
    objects = db.execute("SELECT type FROM sqlite_master WHERE name=? COLLATE NOCASE", (name,)).fetchall()
    if not objects:
        return False
    if objects != [("table",)]:
        raise ValueError("Expected ordinary verification table: " + name)
    info = db.execute(f'PRAGMA table_info("{name}")').fetchall()
    columns = {row[1]: row for row in info}
    actual_pk = tuple(r[1] for r in sorted(info, key=lambda r: r[5]) if r[5])
    if (not set(fields).issubset(columns) or actual_pk != (pk,)
            or any(columns[k][2].upper() != t for k, t in fields.items())
            or any(not columns[k][3] for k in required)):
        raise ValueError("Incompatible verification table: " + name)
    fk = [(r[2], r[3], r[4], r[6]) for r in db.execute(f'PRAGMA foreign_key_list("{name}")')]
    if fk != [("game_versions", "version_id", "id", "NO ACTION")]:
        raise ValueError("Incompatible verification ownership: " + name)
    return True


def _read(store):
    store._check()
    path = store.store.library_path
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if db.execute("PRAGMA user_version").fetchone() != (1,):
            raise ValueError("Master Library schema v1 is required.")
        _table(db, "games", {"id": "TEXT", "title": "TEXT"}, ("id",))
        _table(db, "game_versions", {"id": "TEXT", "game_id": "TEXT", "platform": "TEXT",
               "edition": "TEXT", "is_preferred": "INTEGER"}, ("id",),
               (("games", "game_id", "id", "RESTRICT"),))
        owners = {r[0] for r in db.execute("SELECT id FROM games")}
        ids = set()
        for vid, gid in db.execute("SELECT id,game_id FROM game_versions"):
            _id(vid)
            if gid not in owners:
                raise ValueError("Orphaned game version.")
            ids.add(vid)
        common = {"version_id": "TEXT", "origin": "TEXT", "file_path": "TEXT",
                  "size_bytes": "INTEGER", "sha256": "TEXT", "hash_matched": "INTEGER"}
        records_available = _digital_table(db, "digital_records",
            {**common, "verified_at": "TEXT", "archived_at": "TEXT"}, "version_id", ("origin",))
        events_available = _digital_table(db, "digital_events",
            {**common, "event_id": "INTEGER", "recorded_at": "TEXT"}, "event_id",
            ("version_id", "origin", "recorded_at"))
        records, events = {}, defaultdict(list)
        if records_available:
            for vid, origin, path, size, digest, matched, verified, archived in db.execute(
                    "SELECT version_id,origin,file_path,size_bytes,sha256,hash_matched,verified_at,archived_at "
                    "FROM digital_records ORDER BY version_id"):
                if vid not in ids:
                    raise ValueError("Orphaned digital record.")
                check = _check(origin, path, size, digest, matched)
                if origin == "imported":
                    if verified is not None or archived is not None:
                        raise ValueError("Imported assertion has a file verification timestamp.")
                else:
                    _stamp(verified)
                    _stamp(archived, optional=True)
                records[vid] = VerificationRecord(check, verified, archived)
        if events_available:
            for eid, vid, stamp, origin, path, size, digest, matched in db.execute(
                    "SELECT event_id,version_id,recorded_at,origin,file_path,size_bytes,sha256,hash_matched "
                    "FROM digital_events ORDER BY event_id"):
                if vid not in ids or type(eid) is not int or eid <= 0:
                    raise ValueError("Invalid or orphaned verification event.")
                _stamp(stamp)
                events[vid].append(VerificationEvent(eid, stamp, _check(origin, path, size, digest, matched)))
        db.rollback()
    store._check()
    return ids, records_available, events_available, records, events


def _consistency(exists, record, events, ra, ea):
    if not exists:
        return "version_missing"
    if not ra or not ea:
        return "module_unavailable"
    if record is None:
        return "record_missing" if events else "no_history"
    if not events:
        return "event_missing"
    last = events[-1]
    if record.check != last.check or (record.check.origin == "application"
                                      and record.verified_at != last.recorded_at):
        return "record_event_conflict"
    return "record_event_agree"


def _association(archive, record, exists):
    if not exists:
        return "version_missing"
    if archive.target.kind == "package":
        return "member_history_only"
    if record is None:
        return "no_record"
    if record.check.origin == "imported":
        return "imported_assertion_only"
    if archive.status != "located":
        return "archive_not_located"
    try:
        path = _canonical_path(record.check.file_path)
    except ValueError:
        return "historical_path_not_comparable"
    if path not in archive.observed_paths:
        return "historical_path_differs"
    if record.check.size_bytes != archive.historical_bytes:
        return "historical_size_differs"
    return "historical_path_size_agree_only"


def report_archive_verification(store: PersistentArchiveAssociations, *, view, requests,
                                inventory_authorized=False) -> ArchiveVerificationProvenance:
    """Refresh accounting and read version verification evidence from the bound library.

    Separate read-only snapshots, no atomic cross-resource transaction. Refuse
    association-history changes; legacy paths are never opened or resolved.
    """
    if inventory_authorized is not True:
        raise PermissionError("Explicit inventory authorization required.")
    if type(store) is not PersistentArchiveAssociations:
        raise ValueError("Exact association store required.")
    history = store.history()
    accounting = account_archive_storage(store, view=view, requests=requests,
                                         inventory_authorized=True)
    ids, ra, ea, records, events = _read(store)
    if store.history() != history or accounting.history_revision != len(history):
        raise ValueError("Association history changed during provenance report.")
    locations = []
    for archive in accounting.locations:
        vids = ((archive.target.target_id,) if archive.target.kind == "version"
                else archive.target.member_version_ids)
        rows = []
        for vid in vids:
            record, entries = records.get(vid), tuple(events.get(vid, ()))
            exists = vid in ids
            rows.append(VersionProvenance(vid, exists, record, entries,
                _consistency(exists, record, entries, ra, ea), _association(archive, record, exists)))
        locations.append(LocationProvenance(archive, tuple(rows)))
    return ArchiveVerificationProvenance(accounting, ra, ea, tuple(locations))
