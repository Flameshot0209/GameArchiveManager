"""Read-only staged spreadsheet row versus existing logical game evidence.

A source row is not a persisted game or version. This advisory view cannot
choose an import action and never changes source provenance or a library.
"""
from __future__ import annotations

from dataclasses import dataclass
from contextlib import closing
from pathlib import Path
import sqlite3

from .title_aliases import alias_matches, read_aliases
from .title_identity import game_title_keys


@dataclass(frozen=True)
class StagedIdentityCandidate:
    game_id: str
    title: str
    basis: str
    versions: tuple[tuple[str, str, str], ...]


@dataclass(frozen=True)
class StagedIdentityEvidence:
    source_row: int
    worksheet: str
    source_sha256: str
    source_title: str
    source_platform: str
    candidates: tuple[StagedIdentityCandidate, ...]
    truncated: bool

    def as_text(self) -> str:
        lines = [
            "STAGED SOURCE ROW — EXISTING LIBRARY EVIDENCE (READ-ONLY)",
            f"Worksheet: {self.worksheet} | Source row: {self.source_row}",
            f"Source SHA-256: {self.source_sha256}",
            f"Original title: {self.source_title}",
            f"Original console: {self.source_platform}",
            "Stored-game candidates are NOT approved matches or an import decision.",
        ]
        if not self.candidates:
            lines.append("No exact stored-title or scoped-alias candidates in this snapshot.")
        for candidate in self.candidates:
            versions = ", ".join(
                f"{platform}{' / ' + edition if edition else ''} [version ID: {vid}]"
                for vid, platform, edition in candidate.versions
            ) or "no recorded versions"
            lines.extend((
                f"Candidate game ID: {candidate.game_id}",
                f"  Saved title: {candidate.title}",
                f"  Evidence: {candidate.basis}",
                f"  Existing versions: {versions}",
            ))
        if len(self.candidates) > 1 or self.truncated:
            lines.append(
                "AMBIGUOUS: multiple stored game IDs have title/alias evidence. "
                "Display order is NOT a recommendation or an identity decision."
            )
        if self.truncated:
            lines.append("INCOMPLETE: additional candidate games were omitted by the display limit.")
        lines.append(
            "Review only. Source rows have no game/version IDs. Do not merge, "
            "transfer, auto-attach or skip. Import still requires explicit "
            "decisions and separate fresh-source/SQLite validation."
        )
        return "\n".join(lines)


def staged_identity_evidence(
    plan, row, *, existing_games, existing_aliases=(), max_candidates=8,
) -> StagedIdentityEvidence:
    """Compare prepared original source evidence to a frozen existing snapshot.

    A result only describes the supplied snapshot. It is not a fresh-source
    check, a persistent decision, fuzzy identity inference, or a writer.
    """
    if type(max_candidates) is not int or max_candidates < 1:
        raise ValueError("max_candidates must be a positive integer")
    if row not in plan.rows:
        raise ValueError("Source row is not part of the supplied prepared import")
    keys = game_title_keys(row.title_or_package, (row.platform,))
    candidates = []
    for game in existing_games:
        versions = tuple(
            (v["id"], v["platform"], v["edition"]) for v in game["versions"]
        )
        consoles = tuple(v[1] for v in versions)
        canonical = bool(keys & game_title_keys(game["title"], consoles))
        scoped_alias = any(
            alias["game_id"] == game["id"]
            and alias_matches(
                alias["source_title"], alias["platform"],
                row.title_or_package, row.platform, consoles,
            )
            for alias in existing_aliases
        )
        if not canonical and not scoped_alias:
            continue
        on_console = any(
            platform.casefold().strip() == row.platform.casefold().strip()
            for _, platform, _ in versions
        )
        basis = (
            "same-console saved-title label" if canonical and on_console
            else "other-console saved-title label" if canonical
            else "same-console scoped/global source alias" if on_console
            else "scoped/global source alias for another console"
        )
        candidates.append(StagedIdentityCandidate(
            game["id"], game["title"], basis, versions,
        ))
    # When the bounded panel cannot show every candidate, place direct
    # same-console title labels first, then same-console scoped aliases,
    # followed by evidence for other consoles. This controls *visibility*
    # only: it is never a matching confidence, permission, or import action.
    display_order = {
        "same-console saved-title label": 0,
        "same-console scoped/global source alias": 1,
        "other-console saved-title label": 2,
        "scoped/global source alias for another console": 3,
    }
    candidates.sort(key=lambda candidate: (
        display_order[candidate.basis], candidate.title.casefold(),
        candidate.game_id,
    ))
    return StagedIdentityEvidence(
        row.source_row, plan.worksheet, plan.source_sha256,
        row.title_or_package, row.platform,
        tuple(candidates[:max_candidates]), len(candidates) > max_candidates,
    )


def saved_identity_snapshot_current(database_path, *, existing_games, existing_aliases) -> bool:
    """Compare only title/version/alias identity facts in one read-only transaction.

    A previously displayed candidate is *not* an authorization to import. This
    returns False after any relevant saved-library mutation. Callers must hide
    old advice and require a new prepared review; no DB repair or write occurs.
    """
    expected_games = tuple(sorted((
        game["id"], game["title"], tuple(sorted(
            (version["id"], version["platform"], version["edition"])
            for version in game["versions"]
        )),
    ) for game in existing_games))
    expected_aliases = tuple(sorted(
        (alias["game_id"], alias["source_title"], alias["platform"])
        for alias in existing_aliases
    ))
    path = Path(database_path).expanduser().resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if db.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise RuntimeError("Library schema changed during import review")
        games = {gid: (title, []) for gid, title in db.execute(
            "SELECT id,title FROM games"
        )}
        for vid, gid, platform, edition in db.execute(
            "SELECT id,game_id,platform,edition FROM game_versions"
        ):
            if gid not in games:
                raise RuntimeError("Orphaned version during import review")
            games[gid][1].append((vid, platform, edition))
        current_aliases = tuple(sorted(read_aliases(db)))
        db.rollback()
    current_games = tuple(sorted((
        gid, title, tuple(sorted(versions))
    ) for gid, (title, versions) in games.items()))
    return current_games == expected_games and current_aliases == expected_aliases
