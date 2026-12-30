"""Joint review of aliases that explicitly follow one stable console version."""
from __future__ import annotations

from dataclasses import dataclass

from .title_aliases import read_aliases, source_game_ids, validate_alias_schema
from .title_identity import game_title_keys, version_key


@dataclass(frozen=True)
class MovingAlias:
    alias_id: str
    source_game_id: str
    destination_game_id: str
    title: str
    scope: str
    created_at: str
    version_id: str

    def row(self, *, after=False):
        return (self.alias_id, self.destination_game_id if after else self.source_game_id,
                self.title, self.scope, self.created_at)


def _norm(value):
    return " ".join(value.casefold().split())


def _rows(db):
    if not validate_alias_schema(db):
        return ()
    if tuple(r[1] for r in db.execute("PRAGMA table_info(game_title_aliases)")) != (
        "id", "game_id", "source_title", "platform", "created_at"
    ):
        raise ValueError("Unreviewed alias column order.")
    read_aliases(db)
    return tuple(db.execute("SELECT id,game_id,source_title,platform,created_at "
                            "FROM game_title_aliases ORDER BY id"))


def _versions(db):
    titles = dict(db.execute("SELECT id,title FROM games"))
    versions = {gid: [] for gid in titles}
    for vid, gid, platform in db.execute("SELECT id,game_id,platform FROM game_versions ORDER BY id"):
        versions[gid].append((vid, platform))
    return titles, versions


def _check_projection(db, moves, rows, titles, versions):
    """Check the whole final mapping, including third-party alias/canonical evidence."""
    for move in moves:
        owner = move.destination_game_id
        if tuple(vid for vid, p in versions[owner] if _norm(p) == _norm(move.scope)) != (move.version_id,):
            raise ValueError("Reassigned alias would not cover exactly the moving version.")
        keys = game_title_keys(move.title, (move.scope,))
        for gid, title in titles.items():
            if gid != owner and keys & game_title_keys(title, (p for _, p in versions[gid])):
                raise ValueError("Reassigned alias overlaps another canonical title: " + move.title)
        for aid, gid, name, scope, _ in rows:
            if aid == move.alias_id or gid == owner or (scope and _norm(scope) != _norm(move.scope)):
                continue
            if keys & game_title_keys(name, (scope,) if scope else (p for _, p in versions[gid])):
                raise ValueError("Reassigned alias overlaps another source alias: " + move.title)
        # A saved source label for another stable version is not permission
        # to retarget that historical identity, even if its current title differs.
        for table, title_column, platform_column in (
            ("spreadsheet_import_rows", "title_snapshot", "platform_snapshot"),
            ("gam_package_source_bindings", "source_title", "source_platform"),
        ):
            if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                continue
            for vid, title, platform in db.execute(
                f'SELECT version_id,{title_column},{platform_column} FROM "{table}"'
            ):
                if vid != move.version_id and version_key(title, platform) == version_key(move.title, move.scope):
                    raise ValueError("Reassigned alias overlaps another version's historical source label: " + move.title)


def plan_moving_aliases(db, source, destination, version_id, *, other_changes=(), validate=True):
    """Explicit batch: all source aliases exclusively scoped to this version.

    Global aliases, missing scopes, ambiguous identities, and aliases whose
    scope covers multiple editions remain subject to the existing blockers.
    """
    rows = _rows(db)
    titles, versions = _versions(db)
    platform = next(p for vid, p in versions[source] if vid == version_id)
    moves = tuple(MovingAlias(aid, source, destination, name, scope, created, version_id)
                  for aid, gid, name, scope, created in rows
                  if gid == source and scope and _norm(scope) == _norm(platform))
    if not moves:
        raise ValueError("No source aliases exclusively scoped to the moving console were selected.")
    if tuple(vid for vid, p in versions[source] if _norm(p) == _norm(platform)) != (version_id,):
        raise ValueError("Moving alias scope covers more than one source version.")
    for move in moves:
        if source_game_ids(db, move.title, move.scope) != {source}:
            raise ValueError("Moving alias has ambiguous original identity: " + move.title)
    versions[source] = [(vid, p) for vid, p in versions[source] if vid != version_id]
    versions[destination].append((version_id, platform))
    by_id = {move.alias_id: move for move in (*moves, *other_changes)}
    projected = tuple(by_id[row[0]].row(after=True) if row[0] in by_id else row for row in rows)
    if validate:
        _check_projection(db, moves, projected, titles, versions)
    return moves


def verify_moved_aliases(db, moves):
    if not moves:
        return
    rows = _rows(db)
    titles, versions = _versions(db)
    by_id = {row[0]: row for row in rows}
    for move in moves:
        if by_id.get(move.alias_id) != move.row(after=True):
            raise RuntimeError("Reassigned alias row differs from reviewed mapping.")
        if source_game_ids(db, move.title, move.scope) != {move.destination_game_id}:
            raise RuntimeError("Reassigned alias no longer resolves uniquely.")
    _check_projection(db, moves, rows, titles, versions)
