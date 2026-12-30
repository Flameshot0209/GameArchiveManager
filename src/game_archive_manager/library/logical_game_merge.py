"""Confirmed, development-only logical-game consolidation for a narrow subset.

Only explicitly reviewed disposable libraries may be passed to this backend.
No GUI or production caller is wired to this writer. Existing version IDs
survive; the retired game's original row and version ownership/preferences
remain in the exact validated backup and a linked merge audit. This is not an
automatic restoration mechanism or permission to merge matching names.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from uuid import uuid4

from . import editor_storage
from .logical_game_merge_preview import (
    LogicalGameMergePreview, DistinctEditionMergePreview, _preview, _distinct_preview,
)
from .title_aliases import source_game_ids
from .version_transfer import (
    _checked_scoped_target,
    _json, _make_backup, _record_audit, _verify_extension_creation,
)
from .version_transfer_preview import _snapshot


@dataclass(frozen=True)
class LogicalGameMergeResult:
    retired_game_id: str
    survivor_game_id: str
    retained_version_ids: tuple[str, ...]
    preferred_version_id: str
    backup_path: str
    audit_id: str


def _selected_rows(snapshot, ids):
    _, tables = snapshot
    rows = dict(tables)
    return {
        "games": [row for row in rows["games"] if row[0] in ids],
        "game_versions": [row for row in rows["game_versions"] if row[1] in ids],
    }


def _project(snapshot, plan):
    schema, tables = snapshot
    rows = dict(tables)
    source, survivor = plan.source.game_id, plan.survivor.game_id
    ids = (source, survivor)
    rows["games"] = tuple(row for row in rows["games"] if row[0] != source)
    rows["game_versions"] = tuple(sorted((
        (vid, survivor, platform, edition, int(vid == plan.preferred_version_id))
        if gid in ids else (vid, gid, platform, edition, preferred)
        for vid, gid, platform, edition, preferred in rows["game_versions"]
    ), key=repr))
    return schema, tuple((name, rows[name]) for name, _ in tables)


def _merge_audit(before, projected, plan, backup, *, operation="merge_logical_games"):
    ids = (plan.source.game_id, plan.survivor.game_id)
    metadata = {
        "retired_game_id": ids[0],
        "survivor_game_id": ids[1],
        "pre_merge_state_token": plan.state_token,
        "backup_filename": backup.name,
    }
    return (
        uuid4().hex, operation, _json(ids),
        _json({**metadata, **_selected_rows(before, ids)}),
        _json({**metadata, **_selected_rows(projected, ids)}),
        datetime.now(timezone.utc).isoformat(),
    )


def _with_audit(snapshot, audit):
    schema, tables = snapshot
    return schema, tuple(
        (name, tuple(sorted((*rows, audit), key=repr)) if name == "gam_editor_audit" else rows)
        for name, rows in tables
    )


@editor_storage.scoped_write("import")
def execute_logical_game_merge(
    database_path: str | Path,
    backup_directory: str | Path,
    preview: LogicalGameMergePreview,
    *,
    confirmed: bool = False,
    development_mode: bool = False,
    storage_context=None,
) -> LogicalGameMergeResult:
    """Consolidate two reviewed identities only in an authorized disposable DB.

    Confirmation means the caller has established that the games are genuinely
    the same logical game and accepts retirement of the selected source ID.
    Identical title keys alone are insufficient. No version, attachment, file,
    original spreadsheet or history is deleted. The source game row alone is
    retired; its exact previous identity is preserved for future recovery.
    """
    return _execute_merge(database_path, backup_directory, preview,
                          confirmed=confirmed, development_mode=development_mode, storage_context=storage_context,
                          preview_type=LogicalGameMergePreview, review=_preview,
                          operation="merge_logical_games")


@editor_storage.scoped_write("import")
def execute_distinct_edition_merge(database_path, backup_directory, preview, *,
                                   confirmed=False, development_mode=False, storage_context=None):
    """Preserve every version of explicitly confirmed equivalent logical games.

    Distinct named edition evidence is required on every overlapping console.
    No version record or attachment is retired; same-console identity alone
    remains insufficient for selecting an edition. No production caller.
    """
    return _execute_merge(database_path, backup_directory, preview,
                          confirmed=confirmed, development_mode=development_mode, storage_context=storage_context,
                          preview_type=DistinctEditionMergePreview, review=_distinct_preview,
                          operation="merge_distinct_editions")


def _execute_merge(database_path, backup_directory, preview, *,
                   confirmed, development_mode, storage_context, preview_type, review, operation):
    if development_mode is not True or confirmed is not True:
        raise PermissionError("Merge requires explicit development mode and identity confirmation.")
    if type(preview) is not preview_type:
        raise TypeError("An explicit logical-game merge preview is required for this operation.")
    if not preview.eligible_for_further_review:
        raise ValueError("Merge has unresolved preflight blockers.")
    _checked_scoped_target(storage_context, database_path, backup_directory)
    path = Path(database_path).expanduser().resolve(strict=True)
    if not path.is_file() or str(path) != preview.database_path:
        raise ValueError("Merge preview belongs to a different library.")
    directory = Path(backup_directory).expanduser().resolve()
    if directory == path:
        raise ValueError("Backup directory must not be the library file.")

    _checked_scoped_target(storage_context, path, directory)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=10)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=10000")
        try:
            db.execute("BEGIN IMMEDIATE")
            ids = (preview.source.game_id, preview.survivor.game_id)
            current = review(db, path, ids, preview.preferred_version_id)
            if current != preview or not current.eligible_for_further_review:
                raise ValueError("Library changed since merge review; preview again.")
            before = _snapshot(db)
            backup = _make_backup(path, directory, current.state_token, operation="merge",
                                  **({} if storage_context is None else {"storage_context": storage_context}))
            editor_storage.create_extension(db)
            setup = _snapshot(db)
            _verify_extension_creation(before, setup)
            projected = _project(setup, current)
            audit = _merge_audit(before, projected, current, backup, operation=operation)
            expected = _with_audit(projected, audit)

            # Clear both preferences before reassigning ownership to avoid
            # temporarily violating the one-preferred-per-game unique index.
            db.execute("UPDATE game_versions SET is_preferred=0 WHERE game_id IN (?,?)", ids)
            moved = db.execute(
                "UPDATE game_versions SET game_id=? WHERE game_id=?", (ids[1], ids[0])
            ).rowcount
            if moved != len(current.source.versions):
                raise RuntimeError("Reviewed source version ownership changed.")
            if db.execute(
                "UPDATE game_versions SET is_preferred=1 WHERE id=? AND game_id=?",
                (current.preferred_version_id, ids[1]),
            ).rowcount != 1:
                raise RuntimeError("Reviewed preferred version changed.")
            if db.execute("DELETE FROM games WHERE id=?", (ids[0],)).rowcount != 1:
                raise RuntimeError("Reviewed source game changed.")
            _record_audit(db, audit)

            if _snapshot(db) != expected:
                raise RuntimeError("Merge would change records outside the reviewed operation.")
            if not editor_storage.validate_extension(db):
                raise RuntimeError("Merge audit extension is missing.")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("Merge would break library relationships.")
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("Merged library failed integrity validation.")
            for game in (current.source, current.survivor):
                for version in game.versions:
                    if source_game_ids(db, game.title, version.platform) != {ids[1]}:
                        raise RuntimeError("Merged title no longer resolves uniquely.")
            result = LogicalGameMergeResult(
                ids[0], ids[1], tuple(sorted(v.version_id for v in current.proposed_versions)),
                current.preferred_version_id, str(backup), audit[0],
            )
            if storage_context is not None:
                _checked_scoped_target(storage_context, path, directory)
                storage_context.checked_operation_backup(backup)
            editor_storage.validate_application_projection(storage_context, db, backup)
            db.commit()
            return result
        except BaseException:
            db.rollback()
            raise

