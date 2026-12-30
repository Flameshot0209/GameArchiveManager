"""Read-only Master Library bridge for review-only archive matching.

One SQLite snapshot, no schema installation, archive probes, or persistent
links. Catalog content is evidence for a proposal, not an authorization or
database identity. The caller must refresh/revalidate before a future write.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3

from .archive_matching import (
    ArchiveMatchReport, MatchCatalog, PackageName, ScopedAlias, VersionName,
    _id, _text, match_archive_inventory,
)
from .archive_inventory import ArchiveInventory
from .title_aliases import read_aliases


@dataclass(frozen=True)
class LibraryMatchCatalog:
    catalog: MatchCatalog
    aliases_available: bool
    packages_available: bool
    unversioned_game_ids: tuple[str, ...]
    unmatchable_aliases: tuple[ScopedAlias, ...]


@dataclass(frozen=True)
class LibraryArchiveMatch:
    snapshot: LibraryMatchCatalog
    report: ArchiveMatchReport


def _table(db, name, fields, primary, foreign=(), *, optional=False):
    # Names and identifiers are internal constants, not caller SQL.
    objects = db.execute("SELECT type FROM sqlite_master WHERE name=? COLLATE NOCASE",
                         (name,)).fetchall()
    if not objects:
        if optional:
            return False
        raise ValueError("Required catalog table is missing: " + name)
    if objects != [("table",)]:
        raise ValueError("Expected ordinary catalog table: " + name)
    info = db.execute(f'PRAGMA table_info("{name}")').fetchall()
    columns = {r[1]: r for r in info}
    actual_pk = tuple(r[1] for r in sorted(info, key=lambda r: r[5]) if r[5])
    if (not set(fields).issubset(columns) or actual_pk != primary
            or any(columns[k][2].upper() != typ for k, typ in fields.items())
            or any(not columns[k][3] for k in fields if k not in primary)):
        raise ValueError("Incompatible catalog table: " + name)
    actual_fk = sorted((r[2], r[3], r[4], r[6])
                       for r in db.execute(f'PRAGMA foreign_key_list("{name}")'))
    if actual_fk != sorted(foreign):
        raise ValueError("Incompatible catalog ownership constraints: " + name)
    return True


def read_match_catalog(database_path: str | Path) -> LibraryMatchCatalog:
    """Read an existing schema-v1 database with a single consistent transaction.

    Includes all versions, not just preferred versions. Missing optional
    modules are distinguished from present but empty modules. Orphaned and
    malformed relationships fail closed. Games without versions cannot be
    matched; retain their IDs and any aliases separately for diagnostics.
    """
    path = Path(database_path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("An existing regular library database is required.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        result, _ = _read_catalog_transaction(db)
        db.rollback()
        return result


def _read_catalog_transaction(db):
    """Read identity and preferred IDs within the caller's existing read snapshot."""
    if not db.in_transaction:
        raise ValueError("Catalog read requires an existing transaction.")
    if db.execute("PRAGMA user_version").fetchone()[0] != 1:
        raise ValueError("Master Library schema v1 is required.")
    _table(db, "games", {"id": "TEXT", "title": "TEXT"}, ("id",))
    _table(db, "game_versions",
           {"id": "TEXT", "game_id": "TEXT", "platform": "TEXT",
            "edition": "TEXT", "is_preferred": "INTEGER"}, ("id",),
           (("games", "game_id", "id", "RESTRICT"),))

    games = {}
    for gid, title in db.execute("SELECT id,title FROM games ORDER BY id"):
        _id(gid)
        _text(title, "game title")
        if gid in games:
            raise ValueError("Duplicate game ID.")
        games[gid] = title
    versions = []
    version_owners = set()
    preferred = set()
    preferred_versions = []
    for vid, gid, platform, edition, flag in db.execute(
            "SELECT id,game_id,platform,edition,is_preferred FROM game_versions ORDER BY id"):
        if gid not in games:
            raise ValueError("Orphaned game version.")
        if type(flag) is not int or flag not in (0, 1) or (flag and gid in preferred):
            raise ValueError("Inconsistent preferred version flag.")
        if flag:
            preferred.add(gid)
            preferred_versions.append(vid)
        versions.append(VersionName(gid, vid, games[gid], platform, edition))
        version_owners.add(gid)

    alias_objects = db.execute(
        "SELECT type FROM sqlite_master WHERE name='game_title_aliases' COLLATE NOCASE"
    ).fetchall()
    if alias_objects not in ([], [("table",)]):
        raise ValueError("Expected ordinary alias table.")
    aliases_available = bool(alias_objects)
    aliases = []
    unmatchable_aliases = []
    for gid, name, platform in read_aliases(db):
        alias = ScopedAlias(gid, name, platform)
        if gid not in games:
            raise ValueError("Orphaned title alias.")
        (aliases if gid in version_owners else unmatchable_aliases).append(alias)

    package_fields = dict.fromkeys(("id", "package_name", "platform", "evidence",
        "storage_relationship", "source_sha256", "source_file", "source_rows_json"), "TEXT")
    packages_available = _table(db, "archive_packages", package_fields, ("id",), optional=True)
    members_available = _table(db, "archive_package_members",
        {"package_id": "TEXT", "version_id": "TEXT", "source_row": "INTEGER",
         "original_status": "TEXT"}, ("package_id", "version_id"),
        (("archive_packages", "package_id", "id", "RESTRICT"),
         ("game_versions", "version_id", "id", "RESTRICT")), optional=True)
    if packages_available != members_available:
        raise ValueError("Incomplete package table pair.")
    packages = []
    if packages_available:
        names = {}
        for pid, title, platform in db.execute(
                "SELECT id,package_name,platform FROM archive_packages ORDER BY id"):
            _id(pid)
            _text(title, "package title")
            _text(platform, "package platform")
            if pid in names:
                raise ValueError("Duplicate package ID.")
            names[pid] = (title, platform, [])
        version_ids = {v.version_id for v in versions}
        for pid, vid in db.execute(
                "SELECT package_id,version_id FROM archive_package_members ORDER BY package_id,version_id"):
            if pid not in names or vid not in version_ids:
                raise ValueError("Orphaned package membership.")
            names[pid][2].append(vid)
        for pid, (title, platform, members) in names.items():
            packages.append(PackageName(pid, title, platform, tuple(members)))

    result = LibraryMatchCatalog(
        MatchCatalog(tuple(versions), tuple(aliases), tuple(packages)),
        aliases_available, packages_available,
        tuple(sorted(set(games) - version_owners)), tuple(unmatchable_aliases),
    )
    return result, tuple(sorted(preferred_versions))


def match_library_inventory(database_path: str | Path, inventory: ArchiveInventory, *,
                            platform: str) -> LibraryArchiveMatch:
    """Build a review-only report with the exact catalog snapshot used."""
    snapshot = read_match_catalog(database_path)
    return LibraryArchiveMatch(snapshot,
        match_archive_inventory(inventory, snapshot.catalog, platform=platform))
