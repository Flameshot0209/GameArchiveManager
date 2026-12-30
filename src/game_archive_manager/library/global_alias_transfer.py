"""Explicit preservation of a destination global alias's original coverage.

Only a destination that has exactly one existing version qualifies. Narrowing
preserves that version's title matching evidence; it never grants the incoming
version the global alias. Source global aliases and ambiguous histories remain
blocked. No alias is deleted, duplicated or reassigned.
"""
from __future__ import annotations

from dataclasses import dataclass

from .moving_alias_transfer import _norm, _rows, _versions
from .title_aliases import alias_matches, source_game_ids
from .title_identity import game_title_keys


@dataclass(frozen=True)
class NarrowedAlias:
    alias_id: str
    owner: str
    title: str
    scope: str
    created_at: str
    retained_version_id: str
    original_scopes: tuple[str, ...] = ()

    def row(self, *, after=False):
        return (self.alias_id, self.owner, self.title,
                self.scope if after else "", self.created_at)


def _validate_projection(db, changes, rows, titles, versions):
    for change in changes:
        owner = change.owner
        scope = change.scope
        keys = game_title_keys(change.title, (scope,))
        if tuple(vid for vid, p in versions[owner] if _norm(p) == _norm(scope)) != (change.retained_version_id,):
            raise ValueError("Narrowed alias must retain exactly its original console version.")
        for aid, gid, name, other_scope, _ in rows:
            if aid == change.alias_id:
                continue
            if _norm(name) == _norm(change.title) and _norm(other_scope) == _norm(scope):
                raise ValueError("Narrowing would duplicate an existing alias label and scope.")
            if gid != owner and (not other_scope or _norm(other_scope) == _norm(scope)):
                if keys & game_title_keys(name, (other_scope,) if other_scope else
                                          (p for _, p in versions[gid])):
                    raise ValueError("Narrowed alias has competing alias evidence: " + change.title)
        for gid, title in titles.items():
            if gid != owner and keys & game_title_keys(title, (p for _, p in versions[gid])):
                raise ValueError("Narrowed alias overlaps another canonical title: " + change.title)
        # Refuse any historical matching label on another stable version,
        # including another console. Global aliases can have supplied that
        # evidence even where the current owner does not have that console.
        for table, title_col, platform_col in (
            ("spreadsheet_import_rows", "title_snapshot", "platform_snapshot"),
            ("gam_package_source_bindings", "source_title", "source_platform"),
        ):
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                              (table,)).fetchone():
                continue
            for vid, name, platform in db.execute(
                    f'SELECT version_id,{title_col},{platform_col} FROM "{table}"'):
                if alias_matches(change.title, "", name, platform, change.original_scopes or (scope,)):
                    if vid != change.retained_version_id or _norm(platform) != _norm(scope):
                        raise ValueError("Global alias has conflicting historical source coverage: " + change.title)


def plan_destination_global_aliases(db, source, destination, moving, *, other_changes=(), validate=True):
    rows = _rows(db)
    titles, versions = _versions(db)
    if len(versions[destination]) != 1:
        raise ValueError("Destination global alias narrowing requires exactly one original version.")
    vid, scope = versions[destination][0]
    incoming = next(p for version_id, p in versions[source] if version_id == moving)
    if _norm(scope) == _norm(incoming):
        raise ValueError("Destination already has the incoming console.")
    changes = tuple(NarrowedAlias(aid, gid, name, scope, stamp, vid)
                    for aid, gid, name, old_scope, stamp in rows
                    if gid == destination and old_scope == "")
    if not changes:
        raise ValueError("No destination global aliases selected for narrowing.")
    for change in changes:
        if source_game_ids(db, change.title, scope) != {destination}:
            raise ValueError("Global alias has ambiguous original identity: " + change.title)
    versions[source] = [(v, p) for v, p in versions[source] if v != moving]
    versions[destination].append((moving, incoming))
    by_id = {c.alias_id: c for c in (*changes, *other_changes)}
    projected = tuple(by_id[row[0]].row(after=True) if row[0] in by_id else row for row in rows)
    if validate:
        _validate_projection(db, changes, projected, titles, versions)
    return changes


def verify_narrowed_aliases(db, changes):
    if not changes:
        return
    rows = _rows(db)
    titles, versions = _versions(db)
    by_id = {row[0]: row for row in rows}
    for change in changes:
        if by_id.get(change.alias_id) != change.row(after=True):
            raise RuntimeError("Narrowed alias differs from reviewed mapping.")
        if source_game_ids(db, change.title, change.scope) != {change.owner}:
            raise RuntimeError("Narrowed alias no longer resolves uniquely.")
    _validate_projection(db, changes, rows, titles, versions)


def plan_source_global_aliases(db, source, destination, moving, *, validate=True, other_changes=()):
    """Narrow source globals only with explicit loss-of-coverage review."""
    rows = _rows(db)
    titles, versions = _versions(db)
    remaining = [(vid, p) for vid, p in versions[source] if vid != moving]
    if len(remaining) != 1:
        raise ValueError("Source global alias narrowing requires exactly one remaining version.")
    vid, scope = remaining[0]
    departing = next(p for version_id, p in versions[source] if version_id == moving)
    if _norm(departing) == _norm(scope):
        raise ValueError("Source global alias covers multiple editions on the same console.")
    scopes = tuple(p for _, p in versions[source])
    changes = tuple(NarrowedAlias(aid, gid, name, scope, stamp, vid, scopes)
                    for aid, gid, name, old_scope, stamp in rows
                    if gid == source and old_scope == "")
    if not changes:
        raise ValueError("No source global aliases selected for narrowing.")
    for change in changes:
        if game_title_keys(change.title, scopes) != game_title_keys(change.title, (scope,)):
            raise ValueError("Source global alias loses trusted title keys when narrowed.")
        if any(source_game_ids(db, change.title, p) != {source} for p in scopes):
            raise ValueError("Source global alias has ambiguous original identity: " + change.title)
    versions[source] = remaining
    versions[destination].append((moving, departing))
    by_id = {c.alias_id: c for c in (*changes, *other_changes)}
    projected = tuple(by_id[row[0]].row(after=True) if row[0] in by_id else row for row in rows)
    if validate:
        _validate_projection(db, changes, projected, titles, versions)
    return changes


def validate_joint_alias_projection(db, source, destination, moving, moves, narrowed):
    """Validate all choices against the same final alias and version mapping."""
    from .moving_alias_transfer import _check_projection
    rows = _rows(db)
    titles, versions = _versions(db)
    platform = next(p for vid, p in versions[source] if vid == moving)
    versions[source] = [(v, p) for v, p in versions[source] if v != moving]
    versions[destination].append((moving, platform))
    changes = (*moves, *narrowed)
    by_id = {c.alias_id: c for c in changes}
    if len(by_id) != len(changes):
        raise ValueError("Duplicate selected alias IDs.")
    projected = tuple(by_id[row[0]].row(after=True) if row[0] in by_id else row for row in rows)
    _check_projection(db, moves, projected, titles, versions)
    _validate_projection(db, narrowed, projected, titles, versions)
