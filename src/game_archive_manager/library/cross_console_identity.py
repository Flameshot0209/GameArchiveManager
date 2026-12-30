"""Conservative same-game/different-console grouping for a confirmed import.

The displayed source title remains in import provenance. Only redundant console
qualifiers are stripped to propose a shared logical identity. Never infer game
identity from franchise similarity, editions, sequel numbering, or platform alone.

The read-only planner proposes groups; the transactional consolidator runs ONLY
in the caller's existing backup-protected import transaction.
"""
from __future__ import annotations

from dataclasses import dataclass
import sqlite3
from collections import defaultdict
from typing import Iterable, Mapping

from .import_mapping import PreparedImport
from .title_identity import logical_title, title_key
from .transactional_import import ImportDecision
from .import_provenance import prior_import


@dataclass(frozen=True)
class ConsoleIdentityGroup:
    title: str
    source_rows: tuple[int, ...]
    platforms: tuple[str, ...]


def _norm(value: str) -> str:
    return ' '.join(value.casefold().split())


def plan_console_identities(plan: PreparedImport, *, existing_games: Iterable[Mapping] = ()) -> tuple[ConsoleIdentityGroup,...]:
    """Discover exact-title-equivalent, distinct-console source rows, read-only.

    Only clean, separately importable, one-game source rows qualify. Existing
    logical title collisions or repeated platforms fail closed; they are not
    guesses that should be auto-merged.
    """
    if not isinstance(plan, PreparedImport):
        raise TypeError('Expected PreparedImport')
    occupied = set()
    for game in existing_games:
        occupied.add(_norm(game['title']))
        occupied.update(title_key(game['title'], version['platform'])
                        for version in game.get('versions', ()))
    # Inspect all one-game source rows before filtering review warnings. A
    # duplicate console row still belongs to its identity even when the mapper
    # marks it requires_review; dropping it could approve the remaining subset.
    source_consoles = defaultdict(set)
    repeated_console_titles = set()
    for row in plan.rows:
        try:
            count = int(row.covered_count or '1')
        except ValueError:
            continue
        if count != 1 or not row.title_or_package.strip() or not row.platform.strip():
            continue
        key = title_key(row.title_or_package,row.platform)
        platform = _norm(row.platform)
        if key:
            if platform in source_consoles[key]:
                repeated_console_titles.add(key)
            source_consoles[key].add(platform)
    buckets = defaultdict(list)
    for row in plan.rows:
        if (row.resolution != 'proposed_new' or row.warnings or row.candidate_game_ids or
                row.archival_intent not in {'pending', 'imported_verified'}):
            continue
        try:
            count = int(row.covered_count or '1')
        except ValueError:
            continue
        if count != 1 or not row.title_or_package.strip() or not row.platform.strip():
            continue
        title = logical_title(row.title_or_package,row.platform)
        if title:
            buckets[_norm(title)].append((row,title))
    groups=[]
    for key, rows in buckets.items():
        if len(rows)<2 or key in occupied or key in repeated_console_titles:
            continue
        platforms = tuple(_norm(r.platform) for r,_ in rows)
        if len(set(platforms)) != len(platforms):
            continue
        # Prefer the existing unsuffixed name, otherwise the first original
        # spelling minus its platform qualifier. Never delete edition markers.
        title = next((r.title_or_package.strip() for r,t in rows
                      if _norm(r.title_or_package)==_norm(t)), rows[0][1])
        groups.append(ConsoleIdentityGroup(title,
                tuple(sorted(r.source_row for r,t in rows)),
                tuple(r.platform for r,t in sorted(rows,key=lambda x:x[0].source_row))))
    return tuple(sorted(groups,key=lambda group:group.source_rows))


def eligible_group_rows(groups: Iterable[ConsoleIdentityGroup], plan: PreparedImport,
                        *, decisions: Mapping[int,ImportDecision | None]) -> tuple[int,...]:
    """Only propose automatic in-memory decisions for wholly unreviewed groups.

    A manual skip or manually chosen other action blocks auto-grouping, preserving
    the user's decision instead of silently overriding it.
    """
    eligible=[]
    for group in groups:
        if any((d := decisions.get(n)) is not None and
               (d.action != 'create_game' or d.allow_duplicate)
               for n in group.source_rows):
            continue
        eligible.extend(n for n in group.source_rows if decisions.get(n) is None)
    return tuple(eligible)


def consolidate_in_transaction(db: sqlite3.Connection, plan: PreparedImport,
                               decisions: Iterable[ImportDecision],
                               groups: Iterable[ConsoleIdentityGroup]) -> int:
    """Consolidate newly created source games inside the original transaction.

    Versions, imported status, package membership, and provenance are preserved.
    No game files are touched. Only rows explicitly approved as create_game with
    no override are candidates. Any mismatch aborts the entire import transaction.
    """
    choices={d.source_row:d for d in decisions}
    merged=0
    for group in groups:
        if not all((n in choices and choices[n].action=='create_game'
                    and not choices[n].allow_duplicate) for n in group.source_rows):
            continue
        rows=[]
        for number in group.source_rows:
            record = prior_import(db, plan.source_sha256, plan.worksheet, number)
            if record is None:
                raise ValueError(f'Missing imported console identity row {number}')
            if record.moved:
                raise ValueError('Previously transferred version cannot be automatically regrouped; review its saved identity')
            rows.append((record.original_game_id, record.version_id, record.platform_snapshot))
        if {_norm(r[2]) for r in rows} != {_norm(p) for p in group.platforms}:
            raise ValueError('Console identity group no longer matches approved consoles')
        if len({_norm(r[2]) for r in rows}) != len(rows):
            raise ValueError('Duplicate console in identity group')
        unique_ids={r[0] for r in rows}
        anchor_id=rows[0][0]
        if len(unique_ids)==1:
            continue  # Previously consolidated; idempotent re-import.
        if len(unique_ids)!=len(rows):
            raise ValueError('Partially merged source identity; requires reconciliation')
        for game_id in unique_ids:
            game_title=db.execute('SELECT title FROM games WHERE id=?',(game_id,)).fetchone()
            if not game_title or _norm(logical_title(game_title[0],next(r[2] for r in rows if r[0]==game_id))) != _norm(group.title):
                raise ValueError('Imported title changed during console grouping')
            # No unrelated version may belong to a source game about to merge.
            version_ids={r[1] for r in rows if r[0]==game_id}
            stored={r[0] for r in db.execute('SELECT id FROM game_versions WHERE game_id=?',(game_id,))}
            if stored!=version_ids:
                raise ValueError('A game has other versions; do not auto-merge')
        # Recheck the live library inside the locked writer transaction. A
        # qualified equivalent may have appeared after the review snapshot.
        # Existing names can only lose suffixes matching their stored consoles.
        outside=db.execute('''SELECT g.title,v.platform FROM games g
                           LEFT JOIN game_versions v ON v.game_id=g.id
                           WHERE g.id NOT IN ('''+','.join('?' for _ in unique_ids)+')',
                           tuple(unique_ids)).fetchall()
        if any(_norm(title) == _norm(group.title) or
               (platform is not None and title_key(title,platform) == _norm(group.title))
               for title,platform in outside):
            raise ValueError('Another logical game already has the proposed shared title')
        # Preserve exactly one preferred version; keep source-row ordering.
        db.execute('UPDATE games SET title=? WHERE id=?',(group.title,anchor_id))
        for game_id,version_id,platform in rows[1:]:
            db.execute('UPDATE game_versions SET game_id=?,is_preferred=0 WHERE id=?',
                       (anchor_id,version_id))
            db.execute('UPDATE spreadsheet_import_rows SET game_id=? WHERE source_sha256=? AND worksheet=? AND source_row IN ('+
                       ','.join('?' for _ in group.source_rows)+')',
                       (anchor_id,plan.source_sha256,plan.worksheet,*group.source_rows))
            db.execute('DELETE FROM games WHERE id=?',(game_id,))
            merged+=1
    if db.execute('PRAGMA foreign_key_check').fetchone() is not None:
        raise ValueError('Console grouping violates foreign keys')
    return merged
