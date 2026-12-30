"""Approved, atomic spreadsheet imports into an existing Master Library v1.

Never changes a source CSV/XLSX or game archives. Caller must separately obtain
one explicit ImportDecision for EVERY proposal row (including rows to skip).
No automatic matching/splitting; each applied source row represents one game
version. The backup is created after acquiring SQLite's writer reservation and
immediately before the first database change.

This coordinator intentionally uses a shared SQLite transaction for game and
verification tables. Calling separate modules' connection-opening write methods
would violate all-or-nothing imports; the SQL here is versioned against their
schema and guarded by integration/regression tests.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from typing import Iterable
from uuid import uuid4

from .import_mapping import PreparedImport, PreparedGameRow, prepare_import
from .pre_import_backup import PreImportBackup
from .title_identity import game_title_keys, version_key
from .title_aliases import alias_game_ids, read_aliases
from .import_provenance import prior_import, moved_import_keys

ACTIONS = frozenset({"create_game", "add_version", "use_version", "skip"})


@dataclass(frozen=True)
class ImportDecision:
    source_row: int
    action: str
    game_id: str | None = None
    version_id: str | None = None
    allow_duplicate: bool = False
    display_title: str | None = None  # approved UI title; NOT source evidence


@dataclass(frozen=True)
class ImportResult:
    created_games: int
    added_versions: int
    matched_versions: int
    marked_imported_verified: int
    skipped: int
    already_imported: int
    backup_path: str | None


def _validate_approvals(plan: PreparedImport, decisions: Iterable[ImportDecision]):
    if not isinstance(plan, PreparedImport):
        raise TypeError("An immutable prepared import plan is required.")
    decisions = tuple(decisions)
    rows = {row.source_row: row for row in plan.rows}
    if len(rows) != len(plan.rows):
        raise ValueError("Import plan has duplicate source row numbers.")
    mapping = {}
    for item in decisions:
        if not isinstance(item, ImportDecision):
            raise TypeError("Approval entries must be ImportDecision instances.")
        if type(item.source_row) is not int or item.source_row in mapping:
            raise ValueError("Each source row must have exactly one approval.")
        if item.action not in ACTIONS or type(item.allow_duplicate) is not bool:
            raise ValueError("Invalid approval action or duplicate permission.")
        if item.display_title is not None:
            proposed = item.display_title
            if (item.action != "create_game" or not isinstance(proposed, str) or
                    not proposed or proposed != proposed.strip() or
                    len(proposed) > 512 or any(ord(ch) < 32 or ord(ch) == 127
                                              for ch in proposed)):
                raise ValueError("Only new games may receive a valid approved display title.")
        if item.action == "create_game" and (item.game_id or item.version_id):
            raise ValueError("Creating a game cannot designate an existing ID.")
        if item.action == "add_version" and (not item.game_id or item.version_id):
            raise ValueError("Adding a console version requires only a game ID.")
        if item.action == "use_version" and (not item.version_id or item.game_id):
            raise ValueError("Matching a version requires only a version ID.")
        if item.action == "skip" and (item.game_id or item.version_id or item.allow_duplicate):
            raise ValueError("A skipped row cannot change any record.")
        mapping[item.source_row] = item
    if set(mapping) != set(rows):
        raise ValueError("Every source row, including skipped rows, needs an explicit decision.")
    for source_row, decision in mapping.items():
        row = rows[source_row]
        if decision.action == "skip":
            continue
        if row.resolution == "invalid" or not row.title_or_package.strip() or not row.platform.strip():
            raise ValueError(f"Row {source_row} is invalid; fix it or skip it.")
        if row.archival_intent == "review_status":
            raise ValueError(f"Row {source_row} has an unknown archive status; fix it or skip it.")
        # Packages covering more than one logical game require a separate
        # mapping feature; never turn one package into a fake single game.
        if any("package lists different covered games" in w.lower() or
               "multi-game package" in w.lower() or
               "possible multi-title" in w.lower() or
               "unrecognized logical game count" in w.lower()
               for w in row.warnings):
            raise ValueError(f"Row {source_row} requires explicit multi-game mapping; skip it for now.")
    return mapping


def _fresh_source_rows(plan: PreparedImport):
    source = Path(plan.source_file)
    if not source.is_file() or sha256(source.read_bytes()).hexdigest() != plan.source_sha256:
        raise ValueError("Spreadsheet changed since approval; prepare it again.")
    # Map the same physical columns, regardless of auto-detection changes.
    overrides = {k: v for k, v in plan.column_mapping.items() if v is not None}
    new_plan = prepare_import(
        source, platform_fallback=plan.platform_fallback,
        sheet_name=plan.worksheet, header_row=plan.header_row,
        column_overrides=overrides,
    )
    if (new_plan.source_sha256 != plan.source_sha256 or
            new_plan.headers != plan.headers or
            new_plan.column_mapping != plan.column_mapping or
            len(new_plan.rows) != len(plan.rows)):
        raise ValueError("Import mapping changed since approval; prepare it again.")
    fields = ("source_row", "title_or_package", "platform", "original_status",
              "archival_intent", "covered_games", "linked_record", "vimms_search",
              "size_confidence", "covered_count", "archive_package", "raw_cells")
    for old, new in zip(plan.rows, new_plan.rows):
        if any(getattr(old, field) != getattr(new, field) for field in fields):
            raise ValueError("Import row content changed since approval; prepare it again.")
    return source, new_plan


def _base_schema(connection: sqlite3.Connection):
    if connection.execute("PRAGMA user_version").fetchone()[0] != 1:
        raise RuntimeError("Master Library schema v1 is required.")
    for name, fields in {
        "games": {"id", "title"},
        "game_versions": {"id", "game_id", "platform", "edition", "is_preferred"},
        "digital_records": {"version_id", "origin"},
        "digital_events": {"version_id", "origin", "recorded_at"},
    }.items():
        available = {row[1] for row in connection.execute(f'PRAGMA table_info("{name}")')}
        if not fields.issubset(available):
            raise RuntimeError(f"Required library module must be initialized: {name}.")


def _existing_import(connection, plan, row):
    return prior_import(connection, plan.source_sha256, plan.worksheet, row.source_row)


def _preflight(connection, plan, approvals):
    """Fail before creating/replacing the last good backup where possible."""
    games = {}
    # Validate this optional extension even if a caller omitted aliases from its
    # review snapshot. Final identity checks always read the locked live state.
    read_aliases(connection)
    historical_pairs = moved_import_keys(connection)
    for game_id, title, platform in connection.execute("""
        SELECT g.id,g.title,v.platform FROM games g
        LEFT JOIN game_versions v ON v.game_id=g.id
    """):
        _, platforms = games.setdefault(game_id, (title, []))
        if platform is not None:
            platforms.append(platform)
    existing_pairs = {(key, version_key(title, platform)[1])
                      for title, platforms in games.values()
                      for key in game_title_keys(title, platforms)
                      for platform in platforms}
    seen_new_pairs = set()
    added_platforms = {}
    pending = []
    already = 0
    skipped = 0
    for row in plan.rows:
        decision = approvals[row.source_row]
        if decision.action == "skip":
            skipped += 1
            continue
        old = _existing_import(connection, plan, row)
        if old is not None:
            # The stored original game is historical provenance, not a live
            # owner pointer. A validated transfer chain resolves the current
            # version owner; repeating the original action is always a no-op.
            if decision.display_title is not None and (
                    old.moved or old.current_title != decision.display_title):
                raise ValueError(
                    f"Row {row.source_row} was already imported. "
                    "Reuse the historical import; use the existing-library Title Editor to rename it.")
            if (old.action != decision.action or old.archival_intent != row.archival_intent or
                    old.raw_cells_json != json.dumps(row.raw_cells, ensure_ascii=False)
                    or old.title_snapshot != row.title_or_package
                    or old.platform_snapshot != row.platform):
                raise ValueError(f"Row {row.source_row} was previously imported differently.")
            if decision.action == "use_version" and old.version_id != decision.version_id:
                raise ValueError(f"Row {row.source_row} previously matched a different version.")
            if decision.action == "add_version" and old.original_game_id != decision.game_id:
                raise ValueError(f"Row {row.source_row} previously attached to another game.")
            already += 1
            continue
        source_key = version_key(row.title_or_package, row.platform)
        displayed_title = decision.display_title or row.title_or_package
        visible_key = version_key(displayed_title, row.platform)
        if (decision.action in {"create_game", "add_version"} and not decision.allow_duplicate
                and {source_key, visible_key} & historical_pairs):
            raise ValueError(
                f"Row {row.source_row} matches historical import evidence for a transferred "
                "version. Review and explicitly match the existing version, or confirm a separate record.")
        if decision.action == "create_game":
            # Check BOTH identities. A cosmetic rename must not hide a source
            # duplicate, and a manually chosen title must not create a new one.
            keys = {source_key, visible_key}
            if not all(key[0] for key in keys):
                raise ValueError(f"Row {row.source_row} has no logical game identity; review the title.")
            if not decision.allow_duplicate and (keys & (existing_pairs | seen_new_pairs)):
                raise ValueError(f"Row {row.source_row} conflicts with an existing title/platform identity (in the library or this import) on this console.")
            if not decision.allow_duplicate and any(
                    alias_game_ids(connection, name, row.platform)
                    for name in (row.title_or_package, displayed_title)):
                raise ValueError(f"Row {row.source_row} matches a trusted source alias; review its identity.")
            seen_new_pairs.update(keys)
        elif decision.action == "add_version":
            if decision.game_id not in games:
                raise ValueError(f"Row {row.source_row} targets a missing game.")
            if not decision.allow_duplicate and connection.execute(
                "SELECT 1 FROM game_versions WHERE game_id=? AND platform=? COLLATE NOCASE AND edition=''",
                (decision.game_id, row.platform)
            ).fetchone():
                raise ValueError(f"Row {row.source_row} duplicates a console version for that game.")
            added_platforms.setdefault(decision.game_id, []).append(row.platform)
        elif decision.action == "use_version":
            match = connection.execute("SELECT platform FROM game_versions WHERE id=?", (decision.version_id,)).fetchone()
            if match is None or match[0].casefold() != row.platform.casefold():
                raise ValueError(f"Row {row.source_row} targets a missing or different-console version.")
        pending.append((row, decision))
    # An explicitly mapped addition changes the target game's console set,
    # not its title to the source alias. Check creates against all additions
    # after collecting decisions so row ordering cannot bypass the collision.
    added_version_pairs = set()
    for game_id, additions in added_platforms.items():
        title, stored_platforms = games[game_id]
        platforms = (*stored_platforms, *additions)
        added_version_pairs.update(
            (name, version_key(title, platform)[1])
            for name in game_title_keys(title, platforms) for platform in platforms)
    for row, decision in pending:
        if (decision.action == "create_game" and not decision.allow_duplicate and
                (version_key(row.title_or_package, row.platform) in added_version_pairs or
                 version_key(decision.display_title or row.title_or_package,
                             row.platform) in added_version_pairs)):
            raise ValueError(f"Row {row.source_row} matches an existing title/platform added by this import; approve a match or explicitly allow a separate game.")
    return pending, already, skipped


def _create_import_table(connection):
    connection.execute("""
        CREATE TABLE IF NOT EXISTS spreadsheet_import_rows (
            source_sha256 TEXT NOT NULL,
            worksheet TEXT NOT NULL,
            source_row INTEGER NOT NULL,
            game_id TEXT NOT NULL REFERENCES games(id),
            version_id TEXT NOT NULL REFERENCES game_versions(id),
            action TEXT NOT NULL,
            archival_intent TEXT NOT NULL,
            original_status TEXT NOT NULL,
            source_file TEXT NOT NULL,
            title_snapshot TEXT NOT NULL,
            platform_snapshot TEXT NOT NULL,
            linked_record TEXT NOT NULL,
            vimms_search TEXT NOT NULL,
            size_confidence TEXT NOT NULL,
            covered_games TEXT NOT NULL,
            covered_count TEXT NOT NULL,
            archive_package TEXT NOT NULL,
            raw_cells_json TEXT NOT NULL,
            imported_at TEXT NOT NULL,
            PRIMARY KEY (source_sha256, worksheet, source_row)
        )
    """)


def _mark_imported_in_transaction(connection, version_id, date):
    """Same semantics as DigitalArchive.mark_imported_verified, same txn."""
    existing = connection.execute(
        "SELECT 1 FROM digital_records WHERE version_id=?", (version_id,)
    ).fetchone()
    if existing:
        return False
    connection.execute("INSERT INTO digital_records(version_id, origin) VALUES (?, 'imported')", (version_id,))
    connection.execute("""
        INSERT INTO digital_events(version_id, origin, recorded_at)
        VALUES (?, 'imported', ?)
    """, (version_id, date))
    return True


def execute_approved_import(plan: PreparedImport,
                            decisions: Iterable[ImportDecision],
                            *, database_path: str | Path,
                            backup_directory: str | Path,
                            in_transaction_extension=None,
                            extension_will_write=None, generated_scope=None) -> ImportResult:
    """Apply approved rows as one SQLite transaction, or change nothing.

    The caller must show decisions to a human and obtain approval first.
    This function never auto-approves a mapping based on title similarity.
    """
    if in_transaction_extension is not None and not callable(in_transaction_extension):
        raise TypeError("Transaction extension must be callable")
    if extension_will_write is not None and (not callable(extension_will_write)
                                              or in_transaction_extension is None):
        raise TypeError("Extension preflight requires a callable transaction extension")
    approvals = _validate_approvals(plan, decisions)
    provenance = None
    if generated_scope is not None:
        from .generated_import_execution import GeneratedImportExecution
        if type(generated_scope) is not GeneratedImportExecution:
            raise PermissionError("Exact generated import scope required.")
        provenance = generated_scope._admit(plan, tuple(approvals.values()),
                                            database_path, backup_directory)
    source, independently_parsed = _fresh_source_rows(plan)
    # A caller must not bypass source-derived hazards by changing only
    # PreparedGameRow warnings/resolution after the plan was displayed.
    _validate_approvals(independently_parsed, tuple(approvals.values()))
    db_path = Path(database_path).expanduser().resolve()
    if not db_path.is_file():
        raise FileNotFoundError("Initialize the Master Library before importing.")
    backup = PreImportBackup(db_path, backup_directory)
    if db_path == source.resolve():
        raise ValueError("Source and Master Library must be different files.")

    with closing(sqlite3.connect(db_path, timeout=10)) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=10000")
        if generated_scope is not None:
            connection.execute("PRAGMA temp_store=MEMORY")
        try:
            connection.execute("BEGIN IMMEDIATE")
            if generated_scope is not None:
                generated_scope._admit(plan, tuple(approvals.values()), db_path, backup_directory)
            _base_schema(connection)
            pending, already, skipped = _preflight(connection, plan, approvals)
            needs_extension_write = (in_transaction_extension is not None and
                                     (extension_will_write is None or extension_will_write(connection)))
            if not pending and not needs_extension_write:
                connection.rollback()
                return ImportResult(0, 0, 0, 0, skipped, already, None)

            backup_path = backup.create_backup()
            if generated_scope is not None:
                generated_scope._admit(plan, tuple(approvals.values()), db_path, backup_directory,
                                        backup_path=backup_path)
            # Avoid processing an altered source after validating the snapshot.
            if sha256(source.read_bytes()).hexdigest() != plan.source_sha256:
                raise ValueError("Spreadsheet changed during backup; import cancelled.")
            _create_import_table(connection)
            created = added = matched = marked = 0
            date = datetime.now(timezone.utc).isoformat(timespec="microseconds")
            for row, decision in pending:
                if decision.action == "create_game":
                    game_id, version_id = str(uuid4()), str(uuid4())
                    connection.execute("INSERT INTO games(id,title) VALUES (?,?)",
                                       (game_id, decision.display_title or row.title_or_package))
                    connection.execute("""
                        INSERT INTO game_versions (id,game_id,platform,is_preferred)
                        VALUES (?,?,?,1)
                    """, (version_id, game_id, row.platform))
                    created += 1
                elif decision.action == "add_version":
                    game_id, version_id = decision.game_id, str(uuid4())
                    connection.execute("""
                        INSERT INTO game_versions (id,game_id,platform,is_preferred)
                        VALUES (?,?,?,0)
                    """, (version_id, game_id, row.platform))
                    added += 1
                else:
                    version_id = decision.version_id
                    game_id = connection.execute(
                        "SELECT game_id FROM game_versions WHERE id=?", (version_id,)
                    ).fetchone()[0]
                    matched += 1
                if row.archival_intent == "imported_verified":
                    marked += int(_mark_imported_in_transaction(connection, version_id, date))
                connection.execute("""
                    INSERT INTO spreadsheet_import_rows (
                        source_sha256, worksheet, source_row, game_id, version_id,
                        action, archival_intent, original_status, source_file,
                        title_snapshot, platform_snapshot, linked_record, vimms_search,
                        size_confidence, covered_games, covered_count, archive_package,
                        raw_cells_json, imported_at
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """, (plan.source_sha256, plan.worksheet, row.source_row, game_id,
                      version_id, decision.action, row.archival_intent,
                      row.original_status, str(provenance if provenance is not None else source), row.title_or_package,
                      row.platform, row.linked_record, row.vimms_search,
                      row.size_confidence, row.covered_games, row.covered_count,
                      row.archive_package, json.dumps(row.raw_cells, ensure_ascii=False), date))
            if in_transaction_extension is not None:
                # Internal, explicitly authorized database extension. It shares
                # the game-import transaction and the same validated backup.
                # Any exception rolls back BOTH game and extension writes.
                in_transaction_extension(connection)
            if generated_scope is not None:
                generated_scope._before_commit(plan, tuple(approvals.values()), db_path, backup_directory,
                                               connection=connection)
            connection.commit()
            return ImportResult(created, added, matched, marked, skipped, already, str(backup_path))
        except BaseException:
            connection.rollback()
            raise
