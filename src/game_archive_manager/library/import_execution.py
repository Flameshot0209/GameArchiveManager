"""Explicit import decision bridge: review -> existing-game match -> transaction.

This module does not alter previous library, GUI, backup, or importer modules.
Merely creating a draft, reviewing candidates, or choosing actions is read-only.
The only writer is execute_approved_import, invoked with explicit confirmation.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from contextlib import closing
import sqlite3

from .grid_adapter import LibraryGridAdapter
from .import_mapping import PreparedImport, PreparedGameRow
from .import_review_model import ImportReviewSession
from .transactional_import import ImportDecision, ImportResult, execute_approved_import
from .title_identity import game_title_keys, version_key
from .title_aliases import alias_matches, alias_snapshot
from .import_provenance import prior_import, moved_import_keys

MATCH_WARNINGS = (
    "possible existing game:",
    "more than one possible existing record;",
    "duplicate title/platform in source (first at row",
    "source alias evidence",
)


@dataclass(frozen=True)
class DecisionSummary:
    total: int
    create: int
    attach_version: int
    match_version: int
    skipped: int
    unresolved: int
    needs_special_handling: int

    @property
    def ready(self) -> bool:
        return self.unresolved == 0


class ImportExecutionDraft:
    """Collect deliberate decisions without changing an existing database.

    A previously approved preview can be supplied to retain its explicit
    Create/Skip decisions. It never treats an uncertain match as approved.
    """

    def __init__(self, plan: PreparedImport, *, database_path: str | Path,
                 backup_directory: str | Path,
                 preview: ImportReviewSession | None = None):
        if not isinstance(plan, PreparedImport):
            raise TypeError("Expected PreparedImport")
        self.plan = plan
        self.database_path = Path(database_path)
        self.backup_directory = Path(backup_directory)
        self._items = {r.source_row: r for r in plan.rows}
        if len(self._items) != len(plan.rows):
            raise ValueError("Duplicate source row identifiers")
        self._games = LibraryGridAdapter(self.database_path).load()
        with closing(sqlite3.connect(self.database_path.resolve().as_uri()+'?mode=ro', uri=True)) as db:
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            self._aliases = alias_snapshot(db)
            self._historical_pairs = moved_import_keys(db)
        self._by_game = {g["id"]: g for g in self._games}
        self._by_version = {
            v["id"]: (g, v)
            for g in self._games
            for v in g["versions"]
        }
        self._decisions: dict[int, ImportDecision] = {}
        self._executed = False
        if preview is not None:
            if not isinstance(preview, ImportReviewSession) or preview.plan != plan:
                raise ValueError("Preview approvals must belong to this exact import plan")
            for decision in preview.preview_decisions():
                if decision.action == "create_game":
                    self.create_new(decision.source_row)
                elif decision.action == "skip":
                    self.skip(decision.source_row)
                else:
                    raise ValueError("Unsupported preview decision")

    @property
    def existing_games(self) -> tuple[dict, ...]:
        """Return display options; changing the result cannot edit the library."""
        return tuple({"id": g["id"], "title": g["title"],
                      "versions": tuple({"id": v["id"], "platform": v["platform"],
                                         "edition": v["edition"]} for v in g["versions"])}
                     for g in self._games)

    @property
    def existing_aliases(self) -> tuple[dict, ...]:
        return tuple(dict(item) for item in self._aliases)

    def _row(self, source_row: int) -> PreparedGameRow:
        if type(source_row) is not int or source_row not in self._items:
            raise ValueError("Unknown source row")
        return self._items[source_row]

    def _check_open(self):
        if self._executed:
            raise RuntimeError("This import draft has already been executed")

    @staticmethod
    def _reviewable(row: PreparedGameRow) -> None:
        if (row.resolution == "invalid" or not row.title_or_package.strip() or
                not row.platform.strip() or row.archival_intent not in ("pending", "imported_verified")):
            raise ValueError("Invalid game, console, or archive status; fix the source or skip this row")
        other_warnings = [w for w in row.warnings if not w.casefold().startswith(MATCH_WARNINGS)]
        if other_warnings:
            raise ValueError("Row requires manual source correction or multi-game package mapping")

    def _same_pair_exists(self, row: PreparedGameRow) -> bool:
        key = version_key(row.title_or_package, row.platform)
        alias_collision = any(alias_matches(
            item['source_title'], item['platform'], row.title_or_package, row.platform,
            (v['platform'] for v in self._by_game.get(item['game_id'], {}).get('versions', ())))
            for item in self._aliases)
        return key in self._historical_pairs or alias_collision or any(key[0] in game_title_keys(g["title"], (v["platform"] for v in g["versions"]))
                   and any(version_key(g["title"], v["platform"])[1] == key[1]
                           for v in g["versions"])
                   for g in self._games)

    def create_new(self, source_row: int) -> None:
        """Only unambiguous, nonduplicate clean rows may be added ordinarily."""
        self._check_open()
        row = self._row(source_row)
        if not ImportReviewSession.can_create(row) or self._same_pair_exists(row):
            raise ValueError("Possible duplicate; choose an existing game or explicitly create a separate record")
        key = version_key(row.title_or_package, row.platform)
        if any(n != source_row and d.action == "create_game" and
               version_key(self._items[n].title_or_package, self._items[n].platform) == key
               for n, d in self._decisions.items()):
            raise ValueError("Possible duplicate in this import; explicitly choose a match, skip, or separate game")
        self._decisions[source_row] = ImportDecision(source_row, "create_game")

    def create_separate(self, source_row: int, *, confirm_separate: bool = False) -> None:
        """Explicitly preserve a *separate* logical game despite a title match."""
        self._check_open()
        row = self._row(source_row)
        self._reviewable(row)
        if confirm_separate is not True:
            raise PermissionError("Creating a possible duplicate requires explicit confirmation")
        source_collision = any(
            other.source_row != source_row and
            version_key(other.title_or_package, other.platform) == version_key(row.title_or_package, row.platform)
            for other in self.plan.rows)
        if not (row.candidate_game_ids or self._same_pair_exists(row) or source_collision):
            raise ValueError("No existing similar record; use Create New instead")
        self._decisions[source_row] = ImportDecision(source_row, "create_game", allow_duplicate=True)

    def attach_version(self, source_row: int, game_id: str, *,
                       confirm_title_mismatch: bool = False,
                       allow_duplicate_platform: bool = False) -> None:
        """Add a console version to a user-selected *existing* logical game."""
        self._check_open()
        row = self._row(source_row)
        self._reviewable(row)
        game = self._by_game.get(game_id)
        if game is None:
            raise ValueError("Selected game does not exist in the opened library")
        if (row.title_or_package.strip().casefold() != game["title"].strip().casefold()
                and confirm_title_mismatch is not True):
            raise PermissionError("Different game title; explicitly confirm the match")
        if (version_key(row.title_or_package, row.platform) in self._historical_pairs
                and allow_duplicate_platform is not True):
            raise ValueError("Historical import evidence points to a transferred version; "
                             "review and match the existing version before adding another.")
        has_platform = any(v["platform"].strip().casefold() == row.platform.strip().casefold()
                           for v in game["versions"])
        if has_platform and allow_duplicate_platform is not True:
            raise ValueError("This game already has that console; match its version instead")
        self._decisions[source_row] = ImportDecision(
            source_row, "add_version", game_id=game_id,
            allow_duplicate=bool(allow_duplicate_platform),
        )

    def match_version(self, source_row: int, version_id: str, *,
                      confirm_title_mismatch: bool = False) -> None:
        """Merge this spreadsheet *status* into a specifically chosen version."""
        self._check_open()
        row = self._row(source_row)
        self._reviewable(row)
        found = self._by_version.get(version_id)
        if found is None:
            raise ValueError("Selected console version does not exist")
        game, version = found
        if version["platform"].strip().casefold() != row.platform.strip().casefold():
            raise ValueError("Console mismatch: choose the correct version")
        if (game["title"].strip().casefold() != row.title_or_package.strip().casefold()
                and confirm_title_mismatch is not True):
            raise PermissionError("Different title; explicitly confirm the selected match")
        self._decisions[source_row] = ImportDecision(source_row, "use_version", version_id=version_id)

    def prior_import_evidence(self, source_row: int):
        """Read current ownership separately from the immutable import mapping."""
        self._row(source_row)
        path = self.database_path.expanduser().resolve(strict=True)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            return prior_import(db, self.plan.source_sha256, self.plan.worksheet, source_row)

    def reuse_previous_import(self, source_row: int) -> None:
        """Repeat the historical decision; the locked importer validates a no-op."""
        self._check_open()
        previous = self.prior_import_evidence(source_row)
        if previous is None:
            raise ValueError("This exact source row has not been imported before")
        self._reuse_historical_decision(source_row, previous)

    def reuse_previous_imports(self):
        """Preselect exact historical decisions; final locked checks remain authoritative."""
        self._check_open()
        pending = {}
        path = self.database_path.expanduser().resolve(strict=True)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            for number in self._items:
                if number not in self._decisions:
                    previous = prior_import(db, self.plan.source_sha256, self.plan.worksheet, number)
                    if previous is not None:
                        pending[number] = previous
        for number, previous in pending.items():
            self._reuse_historical_decision(number, previous)
        return frozenset(pending)

    def _reuse_historical_decision(self, source_row, previous):
        if previous.action == "create_game":
            choice = ImportDecision(source_row, "create_game")
        elif previous.action == "add_version":
            choice = ImportDecision(source_row, "add_version", game_id=previous.original_game_id)
        elif previous.action == "use_version":
            choice = ImportDecision(source_row, "use_version", version_id=previous.version_id)
        else:
            raise ValueError("Unsupported prior import decision")
        self._decisions[source_row] = choice

    def skip(self, source_row: int) -> None:
        self._check_open()
        self._row(source_row)
        self._decisions[source_row] = ImportDecision(source_row, "skip")

    def reset(self, source_row: int) -> None:
        self._check_open()
        self._row(source_row)
        self._decisions.pop(source_row, None)

    def set_display_title(self, source_row: int, proposed: str | None) -> str:
        """Set an approved display title on a NEW game decision only.

        Source titles, source hashes, console identities and row evidence stay
        unchanged. This only updates in-memory decisions, not SQLite.
        """
        self._check_open()
        row = self._row(source_row)
        decision = self._decisions.get(source_row)
        if decision is None or decision.action != "create_game":
            raise ValueError("Select an approved new-game row to change its display title")
        if proposed is None:
            proposed = row.title_or_package
        if (not isinstance(proposed, str) or not proposed or
                proposed != proposed.strip() or len(proposed) > 512 or
                any(ord(ch) < 32 or ord(ch) == 127 for ch in proposed)):
            raise ValueError("A display title must be nonblank, trimmed, and contain no control characters")
        effective = None if proposed == row.title_or_package else proposed
        if effective is not None and not decision.allow_duplicate:
            new_key = version_key(proposed, row.platform)
            if new_key in self._historical_pairs:
                raise ValueError("That title matches historical import evidence for a transferred version")
            for game in self._games:
                platforms = tuple(v["platform"] for v in game["versions"])
                if (any(version_key("", platform)[1] == new_key[1]
                        for platform in platforms) and
                        new_key[0] in game_title_keys(game["title"], platforms)):
                    raise ValueError("That title already belongs to a library game on this console")
            if any(alias_matches(alias["source_title"], alias["platform"],
                                 proposed, row.platform,
                                 (v["platform"] for game in self._games
                                  if game["id"] == alias["game_id"]
                                  for v in game["versions"]))
                   for alias in self._aliases):
                raise ValueError("That title matches an existing source alias; review the game identity")
            for other in self.plan.rows:
                if other.source_row == source_row or version_key("", other.platform)[1] != new_key[1]:
                    continue
                other_decision = self._decisions.get(other.source_row)
                titles = (other.title_or_package,
                          (other_decision.display_title if other_decision else None))
                if any(version_key(name, other.platform) == new_key
                       for name in titles if name):
                    raise ValueError("That display title conflicts with another source row on this console")
        self._decisions[source_row] = replace(decision, display_title=effective)
        return effective or row.title_or_package

    def set_display_titles(self, proposed_by_row: dict[int, str]) -> None:
        """Stage a batch atomically in memory, through the existing title guards.

        A collision (including one created by an earlier entry in the same
        batch) restores every prior pending decision. Never writes to SQLite.
        """
        self._check_open()
        if not isinstance(proposed_by_row, dict) or not proposed_by_row:
            raise ValueError("Provide at least one source-row title suggestion")
        previous = self._decisions.copy()
        try:
            for number in sorted(proposed_by_row):
                self.set_display_title(number, proposed_by_row[number])
        except Exception:
            self._decisions = previous
            raise

    def display_title_changes(self) -> dict[int, str]:
        return {number: decision.display_title
                for number, decision in self._decisions.items()
                if decision.action == "create_game" and decision.display_title is not None}

    def decision_for(self, source_row: int) -> ImportDecision | None:
        self._row(source_row)
        return self._decisions.get(source_row)

    def summary(self) -> DecisionSummary:
        actions = [d.action for d in self._decisions.values()]
        return DecisionSummary(
            total=len(self.plan.rows), create=actions.count("create_game"),
            attach_version=actions.count("add_version"),
            match_version=actions.count("use_version"),
            skipped=actions.count("skip"),
            unresolved=len(self.plan.rows) - len(actions),
            needs_special_handling=sum(r.resolution != "proposed_new" for r in self.plan.rows),
        )

    def decisions(self) -> tuple[ImportDecision, ...]:
        if not self.summary().ready:
            raise ValueError("Review each source row before importing")
        return tuple(self._decisions[r.source_row] for r in self.plan.rows)

    def execute(self, *, confirmed: bool = False) -> ImportResult:
        """Commit only after a distinct, explicit UI/user confirmation."""
        self._check_open()
        if confirmed is not True:
            raise PermissionError("Import requires a final explicit confirmation")
        choices = self.decisions()
        result = execute_approved_import(
            self.plan, choices, database_path=self.database_path,
            backup_directory=self.backup_directory,
        )
        self._executed = True
        return result
