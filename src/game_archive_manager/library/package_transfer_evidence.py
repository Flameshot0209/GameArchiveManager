"""Read-only package evidence for stable-ID version transfers.

Complete immutable bindings, not mutable game labels, establish saved package
membership. Legacy or incomplete bindings remain outside the transfer subset.
No source files or archive files are opened, and no binding is backfilled.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import sqlite3

from .package_source_bindings import validate_binding_schema
from .title_identity import version_key
from .title_aliases import source_game_ids


@dataclass(frozen=True)
class BoundPackage:
    package_id: str
    name: str
    platform: str
    version_ids: tuple[str, ...]


def _table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                      (name,)).fetchone() is not None


def validated_package(db: sqlite3.Connection, package_id: str) -> BoundPackage:
    """Check the entire package, not just the selected member."""
    if not validate_binding_schema(db):
        raise ValueError("Legacy package has no immutable source bindings.")
    parent = db.execute(
        "SELECT package_name,platform,evidence,source_sha256,source_rows_json "
        "FROM archive_packages WHERE id=?", (package_id,)
    ).fetchone()
    if parent is None:
        raise ValueError("Package parent is missing.")
    name, platform, evidence, fingerprint, source_rows = parent
    try:
        numbers = json.loads(source_rows)
        if (not isinstance(numbers, list) or not numbers
                or any(type(n) is not int or n < 1 for n in numbers)
                or len(set(numbers)) != len(numbers)):
            raise ValueError
    except (TypeError, ValueError) as exc:
        raise ValueError("Invalid package source row evidence.") from exc
    if (not name.strip() or not platform.strip()
            or evidence not in {"explicit_column_c", "repeated_column_i"}
            or len(fingerprint) != 64
            or any(c not in "0123456789abcdef" for c in fingerprint)):
        raise ValueError("Unsupported package provenance.")
    members = tuple(db.execute(
        "SELECT m.version_id,m.source_row,m.original_status,v.platform "
        "FROM archive_package_members m LEFT JOIN game_versions v ON v.id=m.version_id "
        "WHERE m.package_id=? ORDER BY m.version_id", (package_id,)
    ))
    bindings = tuple(db.execute(
        "SELECT version_id,source_row,original_status,source_platform,"
        "source_sha256,worksheet,source_title FROM gam_package_source_bindings "
        "WHERE package_id=? ORDER BY version_id", (package_id,)
    ))
    if not members or len(members) != len(bindings):
        raise ValueError("Package has incomplete immutable source bindings.")
    if members != tuple(tuple(row[:4]) for row in bindings):
        raise ValueError("Package membership differs from immutable source bindings.")
    if ({row[1] for row in bindings} != set(numbers)
            or len({row[5] for row in bindings}) != 1
            or any(row[4] != fingerprint or not row[5].strip()
                   or not row[6].strip() or row[3] != platform for row in bindings)):
        raise ValueError("Package source binding provenance conflicts.")
    if len({version_key(row[6], row[3]) for row in bindings}) != len(bindings):
        raise ValueError("Package source labels are not distinct.")
    if evidence == "repeated_column_i":
        # Coordinated imports require each source-row mapping to agree with
        # its immutable member binding. Standalone legacy-like repeated
        # packages without this history remain outside the initial subset.
        from .import_provenance import prior_import
        for vid, row_number, status, console, sha, worksheet, title in bindings:
            prior = prior_import(db, sha, worksheet, row_number)
            if (prior is None or prior.version_id != vid
                    or prior.title_snapshot != title or prior.platform_snapshot != console):
                raise ValueError("Repeated package member lacks matching original import evidence.")
    return BoundPackage(package_id, name, platform, tuple(row[0] for row in members))


def affected_bound_packages(db: sqlite3.Connection, source: str, destination: str,
                            moving: str) -> tuple[BoundPackage, ...]:
    """Return complete bindings for every package affecting either game."""
    has_parent = _table(db, "archive_packages")
    has_members = _table(db, "archive_package_members")
    has_bindings = validate_binding_schema(db)
    if has_parent != has_members or (has_bindings and not has_members):
        raise ValueError("Incomplete package schema.")
    if not has_members:
        return ()
    ids = set()
    for table in ("archive_package_members", "gam_package_source_bindings"):
        if table == "gam_package_source_bindings" and not has_bindings:
            continue
        ids.update(row[0] for row in db.execute(
            f'SELECT DISTINCT t.package_id FROM "{table}" t '
            'LEFT JOIN game_versions v ON v.id=t.version_id '
            'WHERE v.game_id IN (?,?) OR t.version_id=?',
            (source, destination, moving)
        ))
    return tuple(validated_package(db, pid) for pid in sorted(ids))


def bound_label_keys(db: sqlite3.Connection) -> frozenset[tuple[str, str]]:
    """Immutable package labels are duplicate-risk evidence, never aliases.

    Protect all saved labels (not merely transferred labels). A package-only
    member has no ordinary import row; its original owner cannot be recovered
    from that row. Restrict new creation only where the bound version exists
    under a different canonical label or the historical label is ambiguous.
    """
    if not validate_binding_schema(db):
        return frozenset()
    keys = set()
    for title, platform, current_title, owner in db.execute(
        "SELECT b.source_title,b.source_platform,g.title,v.game_id "
        "FROM gam_package_source_bindings b "
        "JOIN game_versions v ON v.id=b.version_id JOIN games g ON g.id=v.game_id"
    ):
        if (version_key(title, platform) != version_key(current_title, platform)
                and source_game_ids(db, title, platform) != {owner}):
            keys.add(version_key(title, platform))
    return frozenset(keys)
