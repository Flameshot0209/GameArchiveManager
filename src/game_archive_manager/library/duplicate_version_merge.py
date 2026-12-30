"""Explicit review and narrow consolidation of duplicate console-version records.

Matching platform and edition labels are evidence, not proof of equivalence.
Every conflicting console group needs an explicit retained stable version ID.
Distinct editions, ambiguous labels, and any retiring-version dependencies
remain blocked. No archive files are inspected or modified. Development only.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from uuid import uuid4

from . import editor_storage
from .logical_game_merge import _selected_rows, _with_audit
from .logical_game_merge_preview import LogicalGameMergePreview, _preview
from .logical_game_merge_recovery import _check
from .title_aliases import source_game_ids
from .title_identity import game_title_keys
from .version_transfer import _checked_scoped_target, _json, _make_backup, _record_audit, _verify_extension_creation
from .version_transfer_preview import TransferBlocker, TransferVersion, _VERSION_TABLES, _norm, _snapshot


@dataclass(frozen=True)
class DuplicateVersionEvidence:
    console_key: str
    versions: tuple[TransferVersion, ...]
    classification: str
    retained_version_id: str | None
    # Each tuple identifies one version and the saved rows in each module.
    dependencies: tuple[tuple[str, tuple[tuple[str, int | None], ...]], ...]


@dataclass(frozen=True)
class DuplicateMergePreview:
    merge: LogicalGameMergePreview
    choices: tuple[tuple[str, str], ...]
    groups: tuple[DuplicateVersionEvidence, ...]
    retained_versions: tuple[TransferVersion, ...]
    retired_version_ids: tuple[str, ...]
    blockers: tuple[TransferBlocker, ...]

    @property
    def eligible_for_further_review(self):
        return bool(self.groups) and not self.blockers

    def as_text(self):
        lines = ["DUPLICATE CONSOLE-VERSION RECONCILIATION — READ-ONLY REVIEW",
                 f"Source: {self.merge.source.title} [{self.merge.source.game_id}]",
                 f"Survivor: {self.merge.survivor.title} [{self.merge.survivor.game_id}]",
                 "Matching titles, consoles and edition labels do not prove equivalence."]
        for group in self.groups:
            lines.append(f"\nConsole: {group.console_key} — {group.classification}")
            for version in group.versions:
                owner = (self.merge.source.game_id if version in self.merge.source.versions
                         else self.merge.survivor.game_id)
                label = ("explicitly retained" if version.version_id == group.retained_version_id
                         else "proposed retirement" if version.version_id in self.retired_version_ids
                         else "unresolved")
                lines.append(f"  {version.version_id}: {version.platform} / {version.edition or '(unspecified edition)'}; "
                             f"owner {owner}; {label}" + ("; originally preferred" if version.preferred else ""))
            for vid, counts in group.dependencies:
                lines.append(f"  {vid} saved records: " + ", ".join(
                    f"{table}={'absent' if count is None else count}" for table, count in counts))
        lines.extend(("\nRetained versions:", *(
            f"  {v.version_id}: {v.platform} / {v.edition or '(unspecified edition)'}"
            + ("; preferred" if v.preferred else "") for v in self.retained_versions),
            "\nBlockers:", *(f"  {b.message}" for b in self.blockers)))
        if not self.blockers:
            lines.append("  No known blocker in the narrow review subset.")
        lines.extend(("No files inspected; ownership/verification records are not file verification.",
                      "Retired IDs and original rows require validated backup and audit.",
                      "No writes, automatic equivalence decision or approval performed."))
        return "\n".join(lines)


@dataclass(frozen=True)
class DuplicateMergeResult:
    retired_game_id: str
    survivor_game_id: str
    retained_version_ids: tuple[str, ...]
    retired_version_ids: tuple[str, ...]
    preferred_version_id: str
    backup_path: str
    audit_id: str


def _choices(value):
    if not isinstance(value, (tuple, list)):
        raise ValueError("Supply explicit (console key, retained version ID) choices.")
    pairs = []
    for pair in value:
        if (not isinstance(pair, (tuple, list)) or len(pair) != 2
                or any(not isinstance(x, str) or not x.strip() for x in pair)):
            raise ValueError("Invalid explicit duplicate choice.")
        console, vid = pair
        if console != _norm(console):
            raise ValueError("Use the displayed normalized console key.")
        pairs.append((console, vid))
    if len({p[0] for p in pairs}) != len(pairs):
        raise ValueError("Choose only one retained ID per conflicting console.")
    return tuple(sorted(pairs))


def _review(db, path, ids, preferred, choices):
    _check(db)
    merge = _preview(db, path, ids, preferred)
    blockers = [b for b in merge.blockers if b.code != "duplicate_console"]
    def block(code, message):
        blockers.append(TransferBlocker(code, message))
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    selected = dict(choices)
    if not merge.conflicts:
        block("no_conflicts", "No overlapping consoles; use the ordinary logical-game merge review.")
    if set(selected) - {c.console_key for c in merge.conflicts}:
        block("unknown_choice", "A chosen console is not a current conflict.")
    groups, retired = [], set()
    for conflict in merge.conflicts:
        versions = conflict.versions
        # Do not flatten distinct editions, or equate unspecified with named.
        labels = {_norm(v.edition) for v in versions}
        classification = ("matching explicit edition labels" if len(labels) == 1 and "" not in labels
                          else "all edition labels unspecified" if labels == {""}
                          else "distinct or ambiguous editions")
        choice = selected.get(conflict.console_key)
        valid = choice in {v.version_id for v in versions}
        # Within-game duplicates require their own explicit reconciliation.
        if sum(v in merge.source.versions for v in versions) != 1 or sum(
                v in merge.survivor.versions for v in versions) != 1:
            block("within_game_conflict", f"{conflict.console_key}: overlapping groups must contain one version from each game.")
        if classification == "distinct or ambiguous editions":
            block("edition_conflict", f"{conflict.console_key}: distinct or missing-vs-named editions cannot be consolidated.")
        if not valid:
            block("choice_required", f"{conflict.console_key}: select an explicit retained version ID.")
        dependencies = []
        for v in versions:
            counts = []
            for table in (*_VERSION_TABLES, "spreadsheet_import_rows"):
                count = None if table not in tables else db.execute(
                    f'SELECT COUNT(*) FROM "{table}" WHERE version_id=?', (v.version_id,)).fetchone()[0]
                counts.append((table, count))
                if valid and v.version_id != choice and count:
                    block("retiring_version_history", f"{v.version_id}: {table} contains {count} saved records; retirement blocked.")
            dependencies.append((v.version_id, tuple(counts)))
            if valid and v.version_id != choice and classification != "distinct or ambiguous editions":
                retired.add(v.version_id)
        groups.append(DuplicateVersionEvidence(conflict.console_key, versions, classification,
                                               choice if valid else None, tuple(dependencies)))
    retained = tuple(v for v in merge.proposed_versions if v.version_id not in retired)
    if preferred in retired:
        block("retired_preference", "Choose a preferred version that will remain in the library.")
    if len({_norm(v.platform) for v in retained}) != len(retained):
        block("unresolved_console", "The proposed retained versions still overlap on a console.")
    if retained and game_title_keys(merge.survivor.title, (v.platform for v in retained)) != game_title_keys(
            merge.survivor.title, (v.platform for v in merge.proposed_versions)):
        block("retained_title_context", "Retiring duplicate records changes trusted title keys.")
    return DuplicateMergePreview(merge, choices, tuple(groups), retained, tuple(sorted(retired)), tuple(blockers))


def preview_duplicate_merge(database_path, source_game_id, survivor_game_id, *,
                            preferred_version_id=None, retained_choices=()):
    ids = (source_game_id, survivor_game_id)
    if any(not isinstance(x, str) or not x.strip() for x in ids) or ids[0] == ids[1]:
        raise ValueError("Choose two distinct saved logical game IDs.")
    if preferred_version_id is not None and (not isinstance(preferred_version_id, str) or not preferred_version_id.strip()):
        raise ValueError("Choose an explicit retained preferred version ID.")
    choices = _choices(retained_choices)
    path = Path(database_path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("An existing library is required.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        return _review(db, path, ids, preferred_version_id, choices)


def _project(snapshot, plan):
    schema, tables = snapshot
    rows = dict(tables)
    ids = (plan.merge.source.game_id, plan.merge.survivor.game_id)
    rows["games"] = tuple(r for r in rows["games"] if r[0] != ids[0])
    removed = set(plan.retired_version_ids)
    rows["game_versions"] = tuple(sorted((
        (vid, ids[1], platform, edition, int(vid == plan.merge.preferred_version_id))
        if gid in ids else (vid, gid, platform, edition, preferred)
        for vid, gid, platform, edition, preferred in rows["game_versions"] if vid not in removed
    ), key=repr))
    return schema, tuple((name, rows[name]) for name, _ in tables)


@editor_storage.scoped_write("import")
def execute_duplicate_merge(database_path, backup_directory, preview, *,
                            confirmed=False, development_mode=False, storage_context=None):
    if confirmed is not True or development_mode is not True:
        raise PermissionError("Duplicate consolidation requires explicit identity confirmation and development mode.")
    if not isinstance(preview, DuplicateMergePreview):
        raise TypeError("An explicit duplicate reconciliation preview is required.")
    if not preview.eligible_for_further_review:
        raise ValueError("Duplicate reconciliation has unresolved blockers.")
    _checked_scoped_target(storage_context, database_path, backup_directory)
    path = Path(database_path).expanduser().resolve(strict=True)
    if str(path) != preview.merge.database_path or not path.is_file():
        raise ValueError("Duplicate review belongs to a different library.")
    directory = Path(backup_directory).expanduser().resolve()
    if directory == path:
        raise ValueError("Backup directory must not be the library file.")
    ids = (preview.merge.source.game_id, preview.merge.survivor.game_id)
    _checked_scoped_target(storage_context, path, directory)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=10)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        try:
            db.execute("BEGIN IMMEDIATE")
            plan = _review(db, path, ids, preview.merge.preferred_version_id, preview.choices)
            if plan != preview or not plan.eligible_for_further_review:
                raise ValueError("Library changed since duplicate reconciliation review; preview again.")
            before = _snapshot(db)
            backup = _make_backup(path, directory, plan.merge.state_token, operation="merge",
                                  **({} if storage_context is None else {"storage_context": storage_context}))
            editor_storage.create_extension(db)
            setup = _snapshot(db)
            _verify_extension_creation(before, setup)
            projected = _project(setup, plan)
            meta = {"retired_game_id": ids[0], "survivor_game_id": ids[1],
                    "retained_choices": plan.choices, "retired_version_ids": plan.retired_version_ids,
                    "preferred_version_id": plan.merge.preferred_version_id,
                    "pre_merge_state_token": plan.merge.state_token, "backup_filename": backup.name}
            audit = (uuid4().hex, "merge_duplicate_versions", _json(ids),
                     _json({**meta, **_selected_rows(before, ids)}),
                     _json({**meta, **_selected_rows(projected, ids)}),
                     datetime.now(timezone.utc).isoformat())
            expected = _with_audit(projected, audit)
            if db.execute("UPDATE game_versions SET is_preferred=0 WHERE game_id IN (?,?) AND is_preferred=1",
                          ids).rowcount != 2:
                raise RuntimeError("Original preferences changed.")
            for vid in plan.retired_version_ids:
                if db.execute("DELETE FROM game_versions WHERE id=? AND game_id IN (?,?)",
                              (vid, *ids)).rowcount != 1:
                    raise RuntimeError("Reviewed duplicate record changed.")
            source_retained = sum(v.version_id not in plan.retired_version_ids for v in plan.merge.source.versions)
            if db.execute("UPDATE game_versions SET game_id=? WHERE game_id=?", (ids[1], ids[0])).rowcount != source_retained:
                raise RuntimeError("Reviewed source version ownership changed.")
            if db.execute("UPDATE game_versions SET is_preferred=1 WHERE id=? AND game_id=?",
                          (plan.merge.preferred_version_id, ids[1])).rowcount != 1:
                raise RuntimeError("Reviewed preferred version changed.")
            if db.execute("DELETE FROM games WHERE id=?", (ids[0],)).rowcount != 1:
                raise RuntimeError("Reviewed source game changed.")
            _record_audit(db, audit)
            if _snapshot(db) != expected:
                raise RuntimeError("Consolidation would change records outside the reviewed operation.")
            _check(db)
            for game in (plan.merge.source, plan.merge.survivor):
                for version in game.versions:
                    if source_game_ids(db, game.title, version.platform) != {ids[1]}:
                        raise RuntimeError("Consolidated title no longer resolves uniquely.")
            if storage_context is not None:
                _checked_scoped_target(storage_context, path, directory)
                storage_context.checked_operation_backup(backup)
            editor_storage.validate_application_projection(storage_context, db, backup)
            db.commit()
            return DuplicateMergeResult(ids[0], ids[1],
                tuple(sorted(v.version_id for v in plan.retained_versions)),
                plan.retired_version_ids, plan.merge.preferred_version_id, str(backup), audit[0])
        except BaseException:
            db.rollback()
            raise

