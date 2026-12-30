"""Read-only pending download review from one consistent Master Library snapshot.

Only the recorded preferred version of each game is eligible. Historical
Verified entries are never silently requeued, even if their drive is offline.
Package members require a separate package-aware acquisition plan. A pending
record is not proof of missing files, permission to acquire, or a job lease.
"""
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3

from .archive_match_catalog import LibraryMatchCatalog, _read_catalog_transaction
from .archive_matching import VersionName, _exact, _text
from .source_selection import SourceRequest, SourcePolicy, review_source_candidates


@dataclass(frozen=True)
class PendingVersion:
    version: VersionName
    status: str
    package_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class PendingSnapshot:
    platform: str
    library: LibraryMatchCatalog
    digital_records_available: bool
    rows: tuple[PendingVersion, ...]

    @property
    def pending_version_ids(self):
        return tuple(row.version.version_id for row in self.rows if row.status == "pending")


def _verified_ids(db, catalog):
    objects = db.execute(
        "SELECT type FROM sqlite_master WHERE name='digital_records' COLLATE NOCASE").fetchall()
    if not objects:
        return None
    if objects != [("table",)]:
        raise ValueError("Expected ordinary digital records table.")
    fields = {row[1]: row for row in db.execute("PRAGMA table_info(digital_records)")}
    expected = {"version_id": "TEXT", "origin": "TEXT", "file_path": "TEXT",
                "size_bytes": "INTEGER", "sha256": "TEXT", "verified_at": "TEXT",
                "archived_at": "TEXT", "hash_matched": "INTEGER"}
    if (not set(expected).issubset(fields)
            or any(fields[key][2].upper() != typ for key, typ in expected.items())
            or tuple(r[1] for r in fields.values() if r[5]) != ("version_id",)
            or fields["origin"][3] != 1):
        raise ValueError("Incompatible digital records table.")
    foreign = db.execute("PRAGMA foreign_key_list(digital_records)").fetchall()
    if len(foreign) != 1 or foreign[0][2:5] != ("game_versions", "version_id", "id"):
        raise ValueError("Invalid digital record ownership.")
    known = {row.version_id for row in catalog.versions}
    result = {}
    for vid, origin in db.execute("SELECT version_id,origin FROM digital_records"):
        if vid not in known or vid in result or origin not in ("imported", "application"):
            raise ValueError("Invalid historical digital record.")
        result[vid] = origin
    return result


def read_pending_snapshot(database_path, *, platform, development_mode=False):
    """Review an explicit fixture library; never initialize or probe game files."""
    if development_mode is not True:
        raise PermissionError("Explicit development-only pending review required.")
    return _read_pending_snapshot(database_path, platform=platform)


def read_application_pending(layout, *, platform):
    """Read only the library of an explicit, validated application layout."""
    from ..core.application_layout import ApplicationLayout
    if type(layout) is not ApplicationLayout:
        raise TypeError("An explicit application layout is required")
    if ApplicationLayout._open(layout.root, layout.mode, create=False) != layout:
        raise ValueError("Application layout identity changed")
    return _read_pending_snapshot(layout.library_database(), platform=platform)


def _read_pending_snapshot(database_path, *, platform):
    _text(platform, "selected console")
    path = Path(database_path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("An existing regular library database is required.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        library, preferred = _read_catalog_transaction(db)
        verified = _verified_ids(db, library.catalog)
        memberships = {}
        for package in library.catalog.packages:
            for vid in package.member_version_ids:
                memberships.setdefault(vid, []).append(package.package_id)
        rows = []
        for version in library.catalog.versions:
            if _exact(version.platform) != _exact(platform):
                continue
            vid = version.version_id
            packages = tuple(sorted(memberships.get(vid, ())))
            if verified is not None and vid in verified:
                status = "historical_verified_" + verified[vid]
            elif vid not in preferred:
                status = "not_preferred"
            elif verified is None:
                status = "digital_status_unknown"
            elif packages:
                status = "package_review_required"
            else:
                status = "pending"
            rows.append(PendingVersion(version, status, packages))
        rows.sort(key=lambda row: (_exact(row.version.title), row.version.version_id))
        db.rollback()
    return PendingSnapshot(platform, library, verified is not None, tuple(rows))


def review_pending_sources(snapshot, request, policy, candidates, *, development_mode=False):
    """Use the exact catalog and eligible IDs from a supplied historical snapshot."""
    if development_mode is not True:
        raise PermissionError("Explicit development-only pending review required.")
    if (type(snapshot) is not PendingSnapshot or type(request) is not SourceRequest
            or type(policy) is not SourcePolicy):
        raise ValueError("Exact pending snapshot, request and source policy required.")
    if _exact(snapshot.platform) != _exact(policy.platform):
        raise ValueError("Source policy does not match the selected console.")
    return review_source_candidates(snapshot.library.catalog, snapshot.pending_version_ids,
        request, policy, candidates, development_mode=True)
