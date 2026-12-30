"""Advisory logical-game merge planning; no merge writer or approval.

The initial planning subset deliberately excludes existing alias, import,
package and editor-decision history. All versions remain distinct stable IDs;
same-console versions are conflicts even when their editions differ.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3

from . import editor_storage
from .package_source_bindings import validate_binding_schema
from .title_aliases import read_aliases
from .title_identity import game_title_keys
from .version_transfer_preview import (
    TransferGame, TransferVersion, TransferDependency, TransferBlocker,
    _KNOWN_TABLES, _VERSION_TABLES, _norm, _read_game, _state_token,
    _validate_core_shape,
)


@dataclass(frozen=True)
class MergeConsoleConflict:
    console_key: str
    versions: tuple[TransferVersion, ...]


@dataclass(frozen=True)
class LogicalGameMergePreview:
    source: TransferGame
    survivor: TransferGame
    proposed_versions: tuple[TransferVersion, ...]
    preferred_version_id: str | None
    conflicts: tuple[MergeConsoleConflict, ...]
    dependencies: tuple[TransferDependency, ...]
    blockers: tuple[TransferBlocker, ...]
    database_path: str
    state_token: str

    @property
    def eligible_for_further_review(self) -> bool:
        """No known blocker in this narrow subset; never permission to merge."""
        return not self.blockers

    def as_text(self) -> str:
        lines = [
            "LOGICAL GAME MERGE — READ-ONLY PREFLIGHT",
            f"Proposed survivor: {self.survivor.title} [game ID: {self.survivor.game_id}]",
            f"Proposed retirement: {self.source.title} [game ID: {self.source.game_id}]",
            "Source game ID must remain recoverable in future historical evidence.",
            "No game or version is retired or deleted by this preview.",
            f"Explicit preferred version choice: {self.preferred_version_id or 'unresolved'}",
            "",
            "Existing versions — all IDs retained in the hypothetical mapping:",
        ]
        for game in (self.source, self.survivor):
            for version in game.versions:
                lines.append(
                    f"  {version.platform} / {version.edition or '(base edition)'} "
                    f"[version ID: {version.version_id}] "
                    f"original owner {game.game_id}"
                    + ("; originally preferred" if version.preferred else "")
                )
        lines.extend(("", "Same-console conflicts (no automatic deduplication):"))
        for conflict in self.conflicts:
            lines.append(f"  {conflict.console_key}: " + ", ".join(
                f"{v.version_id} ({v.edition or 'base edition'})" for v in conflict.versions))
        if not self.conflicts:
            lines.append("  None")
        lines.extend(("", "Related saved records across both games (no files inspected):"))
        for dep in self.dependencies:
            lines.append(f"  {dep.table}: {'module absent' if dep.records is None else dep.records}")
        lines.extend(("", "Preflight blockers:"))
        lines.extend(f"  {b.message}" for b in self.blockers)
        if not self.blockers:
            lines.append("  No known blocker in the limited planning subset.")
        lines.extend((
            "",
            "Matching titles are not proof of equivalence.",
            "No merge, write, deletion, backup, file verification or approval performed.",
            "A future merge requires reviewed identity policy, preserved source ID history, "
            "explicit confirmation, locked revalidation, validated backup, audit and rollback.",
        ))
        return "\n".join(lines)


def preview_logical_game_merge(
    database_path: str | Path,
    source_game_id: str,
    survivor_game_id: str,
    *,
    preferred_version_id: str | None = None,
) -> LogicalGameMergePreview:
    """Inspect a proposed consolidation in a single read-only transaction."""
    ids = (source_game_id, survivor_game_id)
    if any(not isinstance(v, str) or not v.strip() for v in ids) or ids[0] == ids[1]:
        raise ValueError("Choose two distinct saved logical game IDs.")
    if preferred_version_id is not None and (
        not isinstance(preferred_version_id, str) or not preferred_version_id.strip()
    ):
        raise ValueError("Choose an explicit existing preferred version ID.")
    path = Path(database_path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("Merge preview requires an existing library file.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        return _preview(db, path, ids, preferred_version_id)


def _preview(db, path, ids, preferred):
    if db.execute("PRAGMA user_version").fetchone()[0] != 1:
        raise ValueError("Master Library schema v1 required.")
    _validate_core_shape(db)
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Library has broken foreign keys; review required.")
    blockers = []
    dependencies = []

    def block(code, message):
        blockers.append(TransferBlocker(code, message))

    schema = tuple(db.execute("SELECT type,name FROM sqlite_master ORDER BY type,name"))
    tables = {name for kind, name in schema if kind == "table" and not name.startswith("sqlite_")}
    unknown = sorted(tables - _KNOWN_TABLES)
    if unknown:
        block("unknown_tables", "Unreviewed library tables: " + ", ".join(unknown))
    triggers = [name for kind, name in schema if kind == "trigger" and name not in {
        "gam_package_binding_no_update", "gam_package_binding_no_delete"}]
    if triggers:
        block("unknown_triggers", "Unreviewed library triggers: " + ", ".join(triggers))
    views = [name for kind, name in schema if kind == "view"]
    if views:
        block("unknown_views", "Unreviewed library views: " + ", ".join(views))
    aliases = read_aliases(db)
    editor_storage.validate_extension(db)
    validate_binding_schema(db)
    source, survivor = (_read_game(db, gid) for gid in ids)
    versions = source.versions + survivor.versions
    by_id = {v.version_id: v for v in versions}
    for game in (source, survivor):
        if (not isinstance(game.title, str) or not game.title.strip()
                or not game.versions
                or sum(v.preferred for v in game.versions) != 1):
            block("invalid_game", f"Invalid title, versions or preferred state for {game.game_id}.")
    raw_versions = db.execute(
        "SELECT id,platform,edition,is_preferred FROM game_versions WHERE game_id IN (?,?)", ids
    ).fetchall()
    if any(not isinstance(vid, str) or not vid.strip()
           or not isinstance(platform, str) or not platform.strip()
           or not isinstance(edition, str) or flag not in (0, 1)
           for vid, platform, edition, flag in raw_versions):
        raise ValueError("Invalid stored version identity or preference.")
    if preferred not in by_id:
        block("preferred_required", "Choose one explicit existing version from either game as preferred.")
    proposed = tuple(TransferVersion(v.version_id, v.platform, v.edition, v.version_id == preferred)
                     for v in versions)
    by_console = {}
    for v in versions:
        by_console.setdefault(_norm(v.platform), []).append(v)
    conflicts = tuple(MergeConsoleConflict(key, tuple(items))
                      for key, items in sorted(by_console.items()) if len(items) > 1)
    if conflicts:
        block("duplicate_console", "Overlapping console versions require separate edition/duplicate review.")
    if not all(isinstance(g.title, str) and g.title.strip() for g in (source, survivor)):
        raise ValueError("Invalid stored logical game title.")
    scopes = tuple(v.platform for v in versions)
    source_keys = game_title_keys(source.title, (v.platform for v in source.versions))
    survivor_keys = game_title_keys(survivor.title, (v.platform for v in survivor.versions))
    future_keys = game_title_keys(survivor.title, scopes)
    if _norm(source.title) != _norm(survivor.title):
        block("title_policy", "Different canonical titles need an explicit identity and former-title policy.")
    if source_keys != future_keys or survivor_keys != future_keys:
        block("title_context_change", "Combined console context changes trusted canonical title keys.")

    # Conservatively retain all competing canonical and alias candidates.
    for gid, title in db.execute("SELECT id,title FROM games ORDER BY id"):
        if gid in ids:
            continue
        other_scopes = tuple(p for p, in db.execute(
            "SELECT platform FROM game_versions WHERE game_id=?", (gid,)))
        if (source_keys | future_keys) & game_title_keys(title, other_scopes):
            block("competing_title", f"Another saved title needs review: {title} [{gid}].")
    for gid, name, scope in aliases:
        if gid in ids:
            continue
        if scope and _norm(scope) not in by_console:
            continue
        other_scopes = (scope,) if scope else tuple(p for p, in db.execute(
            "SELECT platform FROM game_versions WHERE game_id=?", (gid,)))
        if (source_keys | future_keys) & game_title_keys(name, other_scopes):
            block("competing_alias", f"Another saved alias needs review: {name} [{gid}].")

    def count(table, where, params=ids):
        n = None if table not in tables else db.execute(
            f'SELECT COUNT(*) FROM "{table}" WHERE ' + where, params).fetchone()[0]
        dependencies.append(TransferDependency(table, "both selected games", n))
        return n

    owned_versions = "version_id IN (SELECT id FROM game_versions WHERE game_id IN (?,?))"
    for table in _VERSION_TABLES:
        n = count(table, owned_versions)
        if n and table in {"archive_package_members", "gam_package_source_bindings"}:
            block("package_history", f"{table} contains {n} affected rows; merge policy required.")
    if count("spreadsheet_import_rows", "game_id IN (?,?) OR " + owned_versions, ids + ids):
        block("import_history", "Original import ownership and exact reimport history require merge policy.")
    if count("game_title_aliases", "game_id IN (?,?)"):
        block("alias_history", "Affected aliases require a reviewed merge policy.")
    if count("gam_editor_separate", "game_a IN (?,?) OR game_b IN (?,?)", ids + ids):
        block("keep_separate", "Saved Keep Separate decisions must not be overridden.")
    if count("gam_editor_deferred_subjects", "game_id IN (?,?)"):
        block("deferred_history", "Saved Review Later subjects require a reviewed merge policy.")
    audit_count = None
    if "gam_editor_audit" in tables:
        audit_count = 0
        for subjects, in db.execute("SELECT game_ids_json FROM gam_editor_audit"):
            try:
                parsed = json.loads(subjects)
                if not isinstance(parsed, list) or not parsed or any(
                    not isinstance(gid, str) or not gid.strip() for gid in parsed
                ):
                    raise ValueError
            except (TypeError, ValueError) as exc:
                raise ValueError("Invalid saved audit subjects; review required.") from exc
            audit_count += bool(set(parsed).intersection(ids))
        if audit_count:
            block("audit_history", "Affected audit history needs a stable retired-game identity policy.")
    dependencies.append(TransferDependency("gam_editor_audit", "both selected games", audit_count))
    return LogicalGameMergePreview(source, survivor, proposed, preferred if preferred in by_id else None,
                                   conflicts, tuple(dependencies), tuple(blockers), str(path), _state_token(db))


@dataclass(frozen=True)
class DistinctEditionMergePreview(LogicalGameMergePreview):
    """Separate reviewed policy: preserve every named, distinct edition."""

    def as_text(self) -> str:
        text = super().as_text()
        return ("DISTINCT-EDITION PRESERVATION — READ-ONLY REVIEW\n"
                "Every original version ID, edition label and attachment remains. "
                "No version is retired. A console-only source cannot choose between "
                "multiple editions without explicit version review.\n\n"
                + text.replace("LOGICAL GAME MERGE — READ-ONLY PREFLIGHT\n", "")
                      .replace("Same-console conflicts (no automatic deduplication):",
                               "Overlapping consoles (preserve distinct named editions):"))


def _distinct_preview(db, path, ids, preferred):
    plan = _preview(db, path, ids, preferred)
    blockers = [b for b in plan.blockers if b.code != "duplicate_console"]

    def block(code, message):
        blockers.append(TransferBlocker(code, message))

    if not plan.conflicts:
        block("no_edition_overlap", "No overlapping consoles; use ordinary merge review.")
    for group in plan.conflicts:
        editions = [_norm(v.edition) for v in group.versions]
        if not all(editions):
            block("unspecified_edition", f"{group.console_key}: every overlapping edition must have an explicit label.")
        if len(set(editions)) != len(editions):
            block("duplicate_edition", f"{group.console_key}: matching edition labels require separate duplicate review.")
        if not (any(v in plan.source.versions for v in group.versions)
                and any(v in plan.survivor.versions for v in group.versions)):
            block("within_game_overlap", f"{group.console_key}: existing within-game overlap requires separate review.")
    return DistinctEditionMergePreview(**{**vars(plan), "blockers": tuple(blockers)})


def preview_distinct_edition_merge(database_path, source_game_id, survivor_game_id, *,
                                   preferred_version_id=None):
    """Review preservation of distinct editions; no writes or inferred equivalence."""
    ids = (source_game_id, survivor_game_id)
    if any(not isinstance(v, str) or not v.strip() for v in ids) or ids[0] == ids[1]:
        raise ValueError("Choose two distinct saved logical game IDs.")
    if preferred_version_id is not None and (
            not isinstance(preferred_version_id, str) or not preferred_version_id.strip()):
        raise ValueError("Choose an explicit existing preferred version ID.")
    path = Path(database_path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("Merge preview requires an existing library file.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        return _distinct_preview(db, path, ids, preferred_version_id)
