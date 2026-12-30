"""Read-only, narrowly scoped evidence for one logical game.

This inspector never creates tables or performs archive verification. It reads
an existing SQLite library using mode=ro and query_only, and preserves the
difference between title/alias evidence and actual game-file verification.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3

from .title_aliases import read_aliases


@dataclass(frozen=True)
class GameVersionEvidence:
    version_id: str
    platform: str
    edition: str


@dataclass(frozen=True)
class GameEvidence:
    game_id: str
    title: str
    versions: tuple[GameVersionEvidence, ...]
    aliases: tuple[tuple[str, str], ...]

    def as_text(self) -> str:
        lines = [
            "LOGICAL GAME DETAILS — READ-ONLY",
            "A current database snapshot; not an editing or verification action.",
            "",
            f"Title: {self.title}",
            f"Stable game ID: {self.game_id}",
            "",
            f"Console versions ({len(self.versions)}):",
        ]
        if self.versions:
            for version in self.versions:
                edition = f" — {version.edition}" if version.edition else ""
                lines.append(
                    f"  • {version.platform}{edition} "
                    f"[version ID: {version.version_id}]"
                )
        else:
            lines.append("  None")
        lines.extend(("", f"Accepted source-title aliases ({len(self.aliases)}):"))
        if self.aliases:
            for title, scope in self.aliases:
                lines.append(f"  • {title} [{scope or 'all consoles'}]")
        else:
            lines.append("  None")
        lines.extend((
            "",
            "Names, aliases and version records are library metadata.",
            "This inspection does not establish physical ownership, archive",
            "availability, file integrity, or game-file verification.",
            "No changes can be saved or applied from this window.",
        ))
        return "\n".join(lines)


def read_game_evidence(database_path, game_id: str) -> GameEvidence:
    """Open a single consistent read-only snapshot without creating files."""
    if not isinstance(game_id, str) or not game_id:
        raise ValueError("A valid logical game ID is required.")
    path = Path(database_path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("The game evidence source must be an existing SQLite file.")
    with closing(sqlite3.connect(
        path.as_uri() + "?mode=ro", uri=True, timeout=10
    )) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        row = db.execute(
            "SELECT title FROM games WHERE id=?", (game_id,)
        ).fetchone()
        if row is None:
            raise ValueError("The selected logical game no longer exists.")
        versions = tuple(
            GameVersionEvidence(vid, platform, edition or "")
            for vid, platform, edition in db.execute(
                "SELECT id,platform,edition FROM game_versions "
                "WHERE game_id=? ORDER BY platform COLLATE NOCASE,id",
                (game_id,),
            )
        )
        aliases = tuple(
            (name, scope) for gid, name, scope in read_aliases(db)
            if gid == game_id
        )
        db.rollback()
    return GameEvidence(game_id, row[0], versions, aliases)


def read_game_evidence_pair(database_path, game_ids) -> tuple[GameEvidence, GameEvidence]:
    """Read two distinct logical games from the same read-only transaction.

    No inference is made that matching names, consoles or aliases authorize a
    merge. Missing/stale IDs refuse the whole comparison, never a partial view.
    """
    if (not isinstance(game_ids, (tuple, list)) or len(game_ids) != 2
            or any(not isinstance(gid, str) or not gid for gid in game_ids)
            or game_ids[0] == game_ids[1]):
        raise ValueError("Comparison requires two distinct logical game IDs.")
    path = Path(database_path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("Comparison source must be an existing SQLite file.")
    with closing(sqlite3.connect(
        path.as_uri() + "?mode=ro", uri=True, timeout=10
    )) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        try:
            aliases_by_game = {}
            for gid, alias, scope in read_aliases(db):
                aliases_by_game.setdefault(gid, []).append((alias, scope))
            found = []
            for gid in game_ids:
                row = db.execute(
                    "SELECT title FROM games WHERE id=?", (gid,)
                ).fetchone()
                if row is None:
                    raise ValueError(
                        "A recommendation game no longer exists. Refresh review."
                    )
                versions = tuple(
                    GameVersionEvidence(vid, platform, edition or "")
                    for vid, platform, edition in db.execute(
                        "SELECT id,platform,edition FROM game_versions "
                        "WHERE game_id=? ORDER BY platform COLLATE NOCASE,id",
                        (gid,),
                    )
                )
                found.append(GameEvidence(
                    gid, row[0], versions,
                    tuple(aliases_by_game.get(gid, ())),
                ))
            return found[0], found[1]
        finally:
            db.rollback()


def describe_game_differences(
    game_a: GameEvidence, game_b: GameEvidence
) -> str:
    """Summarize *recorded* differences, never adjudicate game identity.

    These are metadata-only comparisons; overlapping console names are not
    evidence that two versions contain the same game or belong together.
    """
    if game_a.game_id == game_b.game_id:
        raise ValueError("Comparison requires two distinct logical game IDs.")

    def display(values):
        return ", ".join(sorted(values, key=str.casefold)) if values else "none"

    def spellings_match(a, b):
        return " ".join(a.casefold().split()) == " ".join(b.casefold().split())

    a_consoles = {version.platform for version in game_a.versions}
    b_consoles = {version.platform for version in game_b.versions}
    same_title = spellings_match(game_a.title, game_b.title)

    # A platform+edition label collision is an item for human review,
    # never evidence of identical files or permission to transfer IDs.
    # Keep all existing version IDs visible, including repeated metadata labels.
    def version_groups(game):
        groups = {}
        for version in game.versions:
            key = (version.platform.casefold().strip(),
                   version.edition.casefold().strip())
            groups.setdefault(key, []).append(version.version_id)
        return groups

    a_versions = version_groups(game_a)
    b_versions = version_groups(game_b)
    overlapping_keys = sorted(a_versions.keys() & b_versions.keys())
    overlap_lines = [
        f"Platform + edition labels present on both IDs: {len(overlapping_keys)}"
    ]
    for platform, edition in overlapping_keys:
        label = f"{platform} / {edition or '(standard/unspecified edition)'}"
        left = ", ".join(sorted(a_versions[(platform, edition)]))
        right = ", ".join(sorted(b_versions[(platform, edition)]))
        overlap_lines.append(
            f"  {label}: Game A version IDs [{left}]; Game B version IDs [{right}]"
        )

    # Show edition differences on a shared console, not just console-only
    # differences. IDs remain attached to their original logical game.
    def exclusive_version_lines(side, owned, other):
        keys = sorted(owned.keys() - other.keys())
        lines = [f"Platform + edition labels only on Game {side}: {len(keys)}"]
        for platform, edition in keys:
            label = f"{platform} / {edition or '(standard/unspecified edition)'}"
            ids = ", ".join(sorted(owned[(platform, edition)]))
            lines.append(f"  {label}: Game {side} version IDs [{ids}]")
        return lines

    exclusive_a = exclusive_version_lines("A", a_versions, b_versions)
    exclusive_b = exclusive_version_lines("B", b_versions, a_versions)
    return "\n".join((
        "RECORDED LIBRARY DIFFERENCES — NOT A MERGE RECOMMENDATION",
        "Title spellings: " + (
            "same after case/whitespace normalization" if same_title
            else "different"
        ),
        f"Console versions recorded: Game A {len(game_a.versions)}; "
        f"Game B {len(game_b.versions)}",
        f"Shared console labels: {display(a_consoles & b_consoles)}",
        f"Only Game A console labels: {display(a_consoles - b_consoles)}",
        f"Only Game B console labels: {display(b_consoles - a_consoles)}",
        f"Accepted source-title aliases: Game A {len(game_a.aliases)}; "
        f"Game B {len(game_b.aliases)}",
        *overlap_lines,
        *exclusive_a,
        *exclusive_b,
        "Matching platform/edition labels may still describe distinct releases. "
        "Do not merge, transfer or remove either version ID based on this review.",
        "Shared console labels do not mean equivalent editions or files. "
        "No game identity, ownership, integrity or merge decision is inferred.",
    ))
