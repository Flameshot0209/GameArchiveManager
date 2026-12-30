"""Read-only alias reconciliation alternatives for a proposed version transfer.

Each alternative is evaluated independently, against the projected console
ownership and every other unchanged alias. This is not an edit plan, and
cannot authorize a transfer, alias rewrite, or a combination of alternatives.
"""
from __future__ import annotations

from dataclasses import dataclass
import sqlite3

from .title_aliases import validate_alias_schema
from .title_identity import game_title_keys


def _norm(value):
    return " ".join(value.casefold().split())


@dataclass(frozen=True)
class AliasAlternative:
    action: str
    owner: str
    scope: str
    covered_version_ids: tuple[str, ...]
    conflicts: tuple[str, ...]


@dataclass(frozen=True)
class AliasReconciliation:
    alias_id: str
    owner: str
    title: str
    scope: str
    created_at: str
    original_version_ids: tuple[str, ...]
    alternatives: tuple[AliasAlternative, ...]


def alias_reconciliation_preview(db: sqlite3.Connection, source: str,
                                 destination: str, moving: str) -> tuple[AliasReconciliation, ...]:
    """Describe individual alternatives without changing any database records."""
    if not db.in_transaction:
        raise RuntimeError("Alias review requires a consistent read transaction.")
    if not validate_alias_schema(db):
        return ()
    titles = dict(db.execute("SELECT id,title FROM games"))
    before = {gid: [] for gid in titles}
    for vid, gid, platform in db.execute("SELECT id,game_id,platform FROM game_versions ORDER BY id"):
        before[gid].append((vid, platform))
    platform = next(p for vid, p in before[source] if vid == moving)
    future = {gid: list(rows) for gid, rows in before.items()}
    future[source] = [(vid, p) for vid, p in future[source] if vid != moving]
    future[destination].append((moving, platform))
    aliases = tuple(db.execute(
        "SELECT id,game_id,source_title,platform,created_at FROM game_title_aliases ORDER BY id"
    ))

    def coverage(rows, scope):
        return tuple(sorted(vid for vid, p in rows if not scope or _norm(p) == _norm(scope)))

    def keys(name, scope, owner):
        return game_title_keys(name, (scope,) if scope else (p for _, p in future[owner]))

    def alternative(aid, name, action, owner, scope):
        ids = coverage(future[owner], scope)
        conflicts = []
        if not ids:
            conflicts.append("No projected version on the selected scope.")
        candidate_keys = keys(name, scope, owner)
        for gid, title in sorted(titles.items()):
            if gid != owner and candidate_keys & keys(title, "", gid):
                conflicts.append(f"Canonical title overlap: {title} [game ID: {gid}]")
        for other_id, gid, other_name, other_scope, _ in aliases:
            if other_id == aid:
                continue
            if _norm(name) == _norm(other_name) and _norm(scope) == _norm(other_scope):
                conflicts.append(f"Duplicate saved alias label/scope [alias ID: {other_id}]")
            elif gid != owner and (not scope or not other_scope or _norm(scope) == _norm(other_scope)):
                if candidate_keys & keys(other_name, other_scope, gid):
                    conflicts.append(f"Competing alias: {other_name} [alias ID: {other_id}; game ID: {gid}]")
        return AliasAlternative(action, owner, scope, ids, tuple(conflicts))

    result = []
    for aid, owner, name, scope, created in aliases:
        if owner not in {source, destination}:
            continue
        if scope and _norm(scope) != _norm(platform) and coverage(before[owner], scope):
            continue  # ordinary retained scope is already reviewed by the transfer policy
        choices = [("Keep existing mapping", owner, scope)]
        if not scope:
            # Narrowing a global label changes its meaning. Show individual
            # scoped possibilities only, never silently split or duplicate it.
            seen = set()
            for _, p in future[owner]:
                if _norm(p) not in seen:
                    choices.append(("Narrow to one retained console", owner, p))
                    seen.add(_norm(p))
        if owner == source and (not scope or _norm(scope) == _norm(platform)):
            choices.append(("Reassign only to moving console", destination, platform))
        result.append(AliasReconciliation(
            aid, owner, name, scope, created, coverage(before[owner], scope),
            tuple(alternative(aid, name, action, gid, p) for action, gid, p in choices),
        ))
    return tuple(result)
