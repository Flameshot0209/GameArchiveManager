"""Read-only, console-scoped aliases shared by review and transaction guards.

The historical editor owns this optional table. Readers never create/migrate it,
and an alias is candidate evidence, never an instruction to merge or skip.
"""
from collections.abc import Mapping
import sqlite3

from .title_identity import game_title_keys, title_key


def _norm(value: str) -> str:
    return " ".join(value.casefold().split())


def validate_alias_schema(db: sqlite3.Connection) -> bool:
    """Accept the historical alias contract, refusing foreign lookalike tables."""
    columns = {r[1]: r for r in db.execute('PRAGMA table_info(game_title_aliases)')}
    if not columns:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='game_title_aliases'").fetchone():
            raise ValueError('Existing alias table has unknown structure')
        return False
    required = {'id', 'game_id', 'source_title', 'platform', 'created_at'}
    if (set(columns) != required or columns['id'][5] != 1 or
            any(columns[name][2].upper() != 'TEXT' for name in required) or
            any(not columns[name][3] for name in required - {'id'})):
        raise ValueError('Existing alias table has unknown structure')
    foreign = db.execute('PRAGMA foreign_key_list(game_title_aliases)').fetchall()
    if len(foreign) != 1 or foreign[0][2:5] != ('games', 'game_id', 'id') or foreign[0][6] != 'RESTRICT':
        raise ValueError('Existing alias table has unsafe ownership constraints')
    unique = False
    for index in db.execute('PRAGMA index_list(game_title_aliases)').fetchall():
        if index[2] and not index[4]:
            name = index[1].replace('"', '""')
            fields = [(r[2], r[4]) for r in db.execute(f'PRAGMA index_xinfo("{name}")') if r[5]]
            if fields == [('source_title', 'NOCASE'), ('platform', 'NOCASE')]:
                unique = True
    if not unique:
        raise ValueError('Existing alias table has unsafe uniqueness constraints')
    return True


def read_aliases(db: sqlite3.Connection) -> tuple[tuple[str, str, str], ...]:
    if not validate_alias_schema(db):
        return ()
    result = []
    for game_id, name, platform, created, owner in db.execute('''
        SELECT a.game_id,a.source_title,a.platform,a.created_at,g.id
        FROM game_title_aliases a LEFT JOIN games g ON a.game_id=g.id
        ORDER BY a.game_id,a.source_title,a.platform
    '''):
        if (owner is None or not isinstance(name, str) or not name.strip() or
                not isinstance(platform, str) or not isinstance(created, str) or not created):
            raise ValueError('Invalid alias ownership or evidence')
        result.append((game_id, name, platform))
    return tuple(result)


def alias_matches(name: str, scope: str, title: str, platform: str, owner_platforms=()) -> bool:
    """Only the actual source console can qualify a scoped alias."""
    if scope and _norm(scope) != _norm(platform):
        return False
    # A global old title carries the renamed game's trusted logical identity
    # across its actual console versions, just as a canonical title does.
    alias_platforms = (scope,) if scope else tuple(owner_platforms) or (platform,)
    return bool(game_title_keys(name, alias_platforms) & game_title_keys(title, (platform,)))


def alias_game_ids(db: sqlite3.Connection, title: str, platform: str) -> frozenset[str]:
    consoles = {}
    for game_id, console in db.execute('SELECT game_id,platform FROM game_versions'):
        consoles.setdefault(game_id, []).append(console)
    return frozenset(game_id for game_id, name, scope in read_aliases(db)
                     if alias_matches(name, scope, title, platform, consoles.get(game_id, ())))


def source_game_ids(db: sqlite3.Connection, title: str, platform: str) -> frozenset[str]:
    """All canonical and alias candidates; ambiguity is deliberately retained."""
    games = {}
    for gid, name, console in db.execute('''SELECT g.id,g.title,v.platform FROM games g
        LEFT JOIN game_versions v ON g.id=v.game_id'''):
        _, consoles = games.setdefault(gid, (name, []))
        if console is not None:
            consoles.append(console)
    keys = game_title_keys(title, (platform,))
    candidates = {gid for gid, (name, consoles) in games.items()
                  if keys & game_title_keys(name, consoles)}
    return frozenset(candidates) | alias_game_ids(db, title, platform)


def alias_snapshot(db: sqlite3.Connection) -> tuple[dict, ...]:
    return tuple(dict(game_id=gid, source_title=name, platform=scope)
                 for gid, name, scope in read_aliases(db))


def validate_alias_snapshot(aliases, game_ids) -> tuple[dict, ...]:
    result = []
    for item in aliases:
        if not isinstance(item, Mapping):
            raise TypeError('Every source alias must be a mapping')
        gid, name, scope = (item.get(k) for k in ('game_id', 'source_title', 'platform'))
        if (not isinstance(gid, str) or gid not in game_ids or
                not isinstance(name, str) or not name.strip() or '\x00' in name or
                not isinstance(scope, str) or '\x00' in scope):
            raise ValueError('Source alias requires a known game ID, title and console scope')
        result.append(dict(game_id=gid, source_title=name, platform=scope))
    return tuple(result)
