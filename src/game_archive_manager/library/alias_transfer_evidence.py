"""Conservative retained-console alias policy for existing-version transfers.

Do not move or rewrite aliases. An affected alias is safe in this subset
only when its explicit scope remains with the same owner and its title
evidence is unambiguous. Global and moved-console scopes require a separate
identity review. This is not a general alias-migration policy.
"""
from __future__ import annotations

from dataclasses import dataclass
import sqlite3

from .title_aliases import read_aliases, source_game_ids
from .title_identity import game_title_keys


@dataclass(frozen=True)
class RetainedScopedAlias:
    game_id: str
    source_title: str
    platform: str
    retained_version_ids: tuple[str, ...]


def _norm(value: str) -> str:
    return " ".join(value.casefold().split())


def retained_scoped_aliases(
    db: sqlite3.Connection, source: str, destination: str, moving_platform: str,
    *, excluded=(),
) -> tuple[RetainedScopedAlias, ...]:
    """Validate unchanged alias ownership and scope in the current transaction.

    Invoke both before and after a move. Canonical qualifier changes are
    independently blocked by transfer preflight. Exact row snapshots protect
    alias IDs, timestamps and audit history, not only these display labels.
    """
    aliases = read_aliases(db)
    affected = {source, destination}
    relevant = tuple(a for a in aliases if a[0] in affected and a not in excluded)
    if not relevant:
        return ()
    games = dict(db.execute("SELECT id,title FROM games"))
    versions = {gid: [] for gid in games}
    for vid, gid, platform in db.execute(
        "SELECT id,game_id,platform FROM game_versions ORDER BY id"
    ):
        if gid not in versions:
            raise ValueError("Version has no saved logical game.")
        versions[gid].append((vid, platform))
    platforms = {gid: tuple(p for _, p in rows) for gid, rows in versions.items()}
    result = []
    for owner, name, scope in relevant:
        label = f"{name!r} [{scope or 'all consoles'}] [game ID: {owner}]"
        if not _norm(scope):
            raise ValueError("Global alias needs explicit ownership review: " + label)
        if _norm(scope) == _norm(moving_platform):
            raise ValueError("Alias on the moving console needs explicit ownership review: " + label)
        retained = tuple(vid for vid, p in versions[owner] if _norm(p) == _norm(scope))
        if not retained:
            raise ValueError("Alias scope lacks a retained console version: " + label)
        if source_game_ids(db, name, scope) != {owner}:
            raise ValueError("Saved alias has ambiguous identity evidence: " + label)

        # Check all conservative keys, not merely one queried spelling.
        # Canonical labels are game-level evidence, including other consoles.
        keys = game_title_keys(name, (scope,))
        for gid, title in games.items():
            if gid != owner and keys & game_title_keys(title, platforms[gid]):
                raise ValueError("Saved alias overlaps another canonical title: " + label)
        for gid, other, other_scope in aliases:
            if gid == owner or (other_scope and _norm(other_scope) != _norm(scope)):
                continue
            other_keys = game_title_keys(other, (other_scope,) if other_scope else platforms[gid])
            if keys & other_keys:
                raise ValueError("Saved alias overlaps another source alias: " + label)
        result.append(RetainedScopedAlias(owner, name, scope, retained))
    return tuple(result)
