"""Read-only recovery review and confirmed inverse of a narrow logical-game merge.

Only disposable development libraries are supported. The original merge backup
is evidence, never a replacement for the current database. Unrelated edits
remain intact; later edits involving either identity require separate review.
No GUI or production restoration is authorized by this backend.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
from uuid import uuid4

from . import editor_storage
from .logical_game_merge import _project, _selected_rows, _with_audit
from .logical_game_merge_preview import _preview, _distinct_preview
from .package_source_bindings import validate_binding_schema
from .title_aliases import read_aliases
from .title_identity import game_title_keys
from .version_transfer import _checked_scoped_target, _json, _make_backup, _record_audit
from .version_transfer_preview import _snapshot, _state_token, _validate_core_shape, _norm


@dataclass(frozen=True)
class MergeRecoveryPreview:
    database_path: str
    backup_path: str
    merge_audit_id: str
    state_token: str
    original_state_token: str
    retired_game_id: str
    survivor_game_id: str
    original_games: tuple[tuple, ...]
    original_versions: tuple[tuple, ...]
    merged_games: tuple[tuple, ...]
    merged_versions: tuple[tuple, ...]

    def as_text(self):
        lines = [
            "LOGICAL GAME MERGE RECOVERY — READ-ONLY REVIEW",
            f"Original merge audit: {self.merge_audit_id}",
            f"Restore retired ID: {self.retired_game_id}",
            f"Keep existing survivor ID: {self.survivor_game_id}",
            f"Validated original backup: {self.backup_path}",
            "Original game titles and version ownership/preferences:",
        ]
        lines.extend(f"  {title} [{gid}]" for gid, title in self.original_games)
        lines.extend(f"  {vid}: {gid} / {platform} / {edition or 'base edition'}"
                     + (" (preferred)" if preferred else "")
                     for vid, gid, platform, edition, preferred in self.original_versions)
        lines.extend(("No whole-database replacement; unrelated rows remain unchanged.",
                      "No write or recovery performed. Explicit confirmation and a new backup required."))
        return "\n".join(lines)


@dataclass(frozen=True)
class DistinctEditionRecoveryPreview(MergeRecoveryPreview):
    def as_text(self):
        return super().as_text().replace("LOGICAL GAME MERGE RECOVERY", "DISTINCT-EDITION MERGE RECOVERY")


@dataclass(frozen=True)
class MergeRecoveryResult:
    restored_game_id: str
    survivor_game_id: str
    backup_path: str
    audit_id: str
    merge_audit_id: str


def _open_read(path):
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)
    db.execute("PRAGMA query_only=ON")
    db.execute("BEGIN")
    return db


def _check(db):
    if db.execute("PRAGMA user_version").fetchone() != (1,):
        raise ValueError("Master Library schema v1 required.")
    _validate_core_shape(db)
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or db.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("Library integrity or foreign keys invalid.")
    editor_storage.validate_extension(db)
    validate_binding_schema(db)
    read_aliases(db)


def _recover_preview(db, path, backup, audit_id, *, distinct=False):
    _check(db)
    if not editor_storage.validate_extension(db):
        raise ValueError("Merge audit is missing.")
    row = db.execute("SELECT * FROM gam_editor_audit WHERE id=?", (audit_id,)).fetchone()
    operation = "merge_distinct_editions" if distinct else "merge_logical_games"
    if row is None or row[1] != operation:
        raise ValueError("Choose an existing logical-game merge audit.")
    try:
        subjects = json.loads(row[2])
        if not isinstance(subjects, list):
            raise ValueError
        ids = tuple(subjects)
        old, new = json.loads(row[3]), json.loads(row[4])
        fields = {"retired_game_id", "survivor_game_id", "pre_merge_state_token",
                  "backup_filename", "games", "game_versions"}
        if (len(ids) != 2 or ids[0] == ids[1] or any(not isinstance(v, str) or not v.strip() for v in ids)
                or set(old) != fields or set(new) != fields):
            raise ValueError
        source, survivor = ids
        metadata = fields - {"games", "game_versions"}
        if (any(old[k] != new[k] for k in metadata)
                or (old["retired_game_id"], old["survivor_game_id"]) != ids
                or not re.fullmatch(r"master_library\.pre_merge\.[0-9a-f]{32}\.sqlite3", old["backup_filename"])
                or old["backup_filename"] != backup.name):
            raise ValueError
        token = old["pre_merge_state_token"]
        if not re.fullmatch(r"[0-9a-f]{64}", token):
            raise ValueError
        choices = [v[0] for v in new["game_versions"] if type(v[4]) is int and v[4] == 1]
        if len(choices) != 1:
            raise ValueError
    except (TypeError, ValueError, KeyError, IndexError, AttributeError) as exc:
        raise ValueError("Malformed or mismatched merge audit/backup evidence.") from exc

    with closing(_open_read(backup)) as original:
        _check(original)
        if _state_token(original) != token:
            raise ValueError("Original backup does not match merge state token.")
        review = _distinct_preview if distinct else _preview
        plan = review(original, backup, ids, choices[0])
        if not plan.eligible_for_further_review:
            raise ValueError("Original merge policy cannot be validated.")
        prior = _snapshot(original)
        merged = _project(prior, plan)
        # Validate exact original and projected rows, including the audit's ordering.
        if (_json(old["games"]) != _json(_selected_rows(prior, ids)["games"])
                or _json(old["game_versions"]) != _json(_selected_rows(prior, ids)["game_versions"])
                or _json(new["games"]) != _json(_selected_rows(merged, ids)["games"])
                or _json(new["game_versions"]) != _json(_selected_rows(merged, ids)["game_versions"])):
            raise ValueError("Merge audit rows do not match validated backup projection.")
        # The only automatic schema addition allowed by the original writer is
        # the existing editor extension. A later schema change requires review.
        with closing(sqlite3.connect(":memory:")) as scratch:
            original.backup(scratch)
            scratch.execute("BEGIN")
            editor_storage.create_extension(scratch)
            expected_schema = _snapshot(scratch)[0]
    current = _snapshot(db)
    if current[0] != expected_schema:
        raise ValueError("Library schema changed since merge; separate recovery review required.")
    if _selected_rows(current, ids) != _selected_rows(merged, ids):
        raise ValueError("Merged game rows changed since merge; separate recovery review required.")
    actual_audits = dict((r[0], r) for r in dict(current[1])["gam_editor_audit"])
    prior_audits = dict((r[0], r) for r in dict(prior[1]).get("gam_editor_audit", ()))
    if audit_id in prior_audits or any(actual_audits.get(k) != v for k, v in prior_audits.items()):
        raise ValueError("Prior audit evidence was changed or removed.")
    for aid, item in actual_audits.items():
        if aid == audit_id or aid in prior_audits:
            continue
        subjects = json.loads(item[2])
        if not isinstance(subjects, list) or any(not isinstance(gid, str) for gid in subjects):
            raise ValueError("Invalid subsequent audit evidence.")
        if set(subjects) & set(ids):
            raise ValueError("Later editor history involves the merged identities; recovery blocked.")
    tables = dict(current[1])
    def affected(table, predicate, args):
        return table in tables and db.execute(
            f'SELECT 1 FROM "{table}" WHERE {predicate} LIMIT 1', args
        ).fetchone() is not None
    owned = "version_id IN (SELECT id FROM game_versions WHERE game_id=?)"
    if any(affected(table, owned, (survivor,)) for table in
           ("archive_package_members", "gam_package_source_bindings")):
        raise ValueError("New package history requires separate recovery review.")
    if affected("spreadsheet_import_rows", "game_id IN (?,?) OR " + owned, (*ids, survivor)):
        raise ValueError("New import history requires separate recovery review.")
    if (affected("game_title_aliases", "game_id IN (?,?)", ids)
            or affected("gam_editor_separate", "game_a IN (?,?) OR game_b IN (?,?)", ids + ids)
            or affected("gam_editor_deferred_subjects", "game_id IN (?,?)", ids)):
        raise ValueError("New identity or reconciliation history requires separate recovery review.")
    # Restoring the two intentionally equivalent historical titles is allowed;
    # any third competing identity is not.
    scopes = [v[2] for v in old["game_versions"]]
    keys = game_title_keys(plan.survivor.title, scopes)
    for gid, title in db.execute("SELECT id,title FROM games"):
        if gid in ids:
            continue
        platforms = tuple(p for p, in db.execute("SELECT platform FROM game_versions WHERE game_id=?", (gid,)))
        if keys & game_title_keys(title, platforms):
            raise ValueError("New competing canonical identity; recovery blocked.")
    for gid, title, scope in read_aliases(db):
        if scope and _norm(scope) not in {_norm(p) for p in scopes}:
            continue
        platforms = (scope,) if scope else tuple(p for p, in db.execute(
            "SELECT platform FROM game_versions WHERE game_id=?", (gid,)))
        if keys & game_title_keys(title, platforms):
            raise ValueError("New competing alias identity; recovery blocked.")
    # Ownership and verification records are keyed by stable version IDs;
    # changes in those records are preserved, not reverted by recovery.
    preview_type = DistinctEditionRecoveryPreview if distinct else MergeRecoveryPreview
    return preview_type(str(path), str(backup), audit_id, _state_token(db), token,
                                source, survivor, tuple(map(tuple, old["games"])),
                                tuple(map(tuple, old["game_versions"])), tuple(map(tuple, new["games"])),
                                tuple(map(tuple, new["game_versions"])))


def _paths(database_path, original_backup_path):
    path = Path(database_path).expanduser().resolve(strict=True)
    backup = Path(original_backup_path).expanduser().resolve(strict=True)
    if not path.is_file() or not backup.is_file() or path.samefile(backup):
        raise ValueError("Current library and original backup must be separate existing files.")
    return path, backup


def preview_merge_recovery(database_path, original_backup_path, merge_audit_id):
    path, backup = _paths(database_path, original_backup_path)
    if not isinstance(merge_audit_id, str) or not merge_audit_id.strip():
        raise ValueError("An explicit merge audit ID is required.")
    with closing(_open_read(path)) as db:
        return _recover_preview(db, path, backup, merge_audit_id)


def preview_distinct_edition_recovery(database_path, original_backup_path, merge_audit_id):
    path, backup = _paths(database_path, original_backup_path)
    if not isinstance(merge_audit_id, str) or not merge_audit_id.strip():
        raise ValueError("An explicit merge audit ID is required.")
    with closing(_open_read(path)) as db:
        return _recover_preview(db, path, backup, merge_audit_id, distinct=True)


def _inverse(snapshot, plan):
    schema, tables = snapshot
    rows = dict(tables)
    ids = {plan.retired_game_id, plan.survivor_game_id}
    rows["games"] = tuple(sorted((*[r for r in rows["games"] if r[0] not in ids],
                                  *plan.original_games), key=repr))
    rows["game_versions"] = tuple(sorted((*[r for r in rows["game_versions"] if r[1] not in ids],
                                          *plan.original_versions), key=repr))
    return schema, tuple((name, rows[name]) for name, _ in tables)


@editor_storage.scoped_write("recovery")
def execute_merge_recovery(database_path, backup_directory, preview, *,
                           confirmed=False, development_mode=False, storage_context=None):
    return _execute_recovery(database_path, backup_directory, preview,
                             confirmed=confirmed, development_mode=development_mode, storage_context=storage_context, distinct=False)


@editor_storage.scoped_write("recovery")
def execute_distinct_edition_recovery(database_path, backup_directory, preview, *,
                                      confirmed=False, development_mode=False, storage_context=None):
    return _execute_recovery(database_path, backup_directory, preview,
                             confirmed=confirmed, development_mode=development_mode, storage_context=storage_context, distinct=True)


def _execute_recovery(database_path, backup_directory, preview, *,
                      confirmed, development_mode, storage_context, distinct):
    if confirmed is not True or development_mode is not True:
        raise PermissionError("Recovery requires explicit confirmation and development mode.")
    preview_type = DistinctEditionRecoveryPreview if distinct else MergeRecoveryPreview
    if type(preview) is not preview_type:
        raise TypeError("An explicit merge recovery preview is required for this operation.")
    _checked_scoped_target(storage_context, database_path, backup_directory)
    if storage_context is not None:
        storage_context.checked_operation_backup(Path(preview.backup_path))
    path, backup = _paths(database_path, preview.backup_path)
    if str(path) != preview.database_path:
        raise ValueError("Recovery preview belongs to a different library.")
    directory = Path(backup_directory).expanduser().resolve()
    if directory == path or directory == backup:
        raise ValueError("Recovery backup directory cannot be a library file.")
    _checked_scoped_target(storage_context, path, directory)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=10)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        try:
            db.execute("BEGIN IMMEDIATE")
            if storage_context is not None:
                storage_context.checked_operation_backup(backup)
            current = _recover_preview(db, path, backup, preview.merge_audit_id, distinct=distinct)
            if storage_context is not None:
                storage_context.checked_operation_backup(backup)
            if current != preview:
                raise ValueError("Library changed since recovery review; preview again.")
            before = _snapshot(db)
            safety = _make_backup(path, directory, current.state_token, operation="recovery",
                                  **({} if storage_context is None else {"storage_context": storage_context}))
            projected = _inverse(before, current)
            ids = (current.retired_game_id, current.survivor_game_id)
            meta = {"merge_audit_id": current.merge_audit_id,
                    "original_backup_filename": backup.name,
                    "recovery_backup_filename": safety.name,
                    "pre_recovery_state_token": current.state_token}
            operation = "recover_distinct_edition_merge" if distinct else "recover_logical_game_merge"
            audit = (uuid4().hex, operation, _json(ids),
                     _json({**meta, **_selected_rows(before, ids)}),
                     _json({**meta, **_selected_rows(projected, ids)}),
                     datetime.now(timezone.utc).isoformat())
            expected = _with_audit(projected, audit)
            db.execute("INSERT INTO games VALUES (?,?)",
                       next(row for row in current.original_games if row[0] == ids[0]))
            db.execute("UPDATE game_versions SET is_preferred=0 WHERE game_id=?", (ids[1],))
            for vid, owner, _, _, preferred in current.original_versions:
                if db.execute("UPDATE game_versions SET game_id=?,is_preferred=? WHERE id=? AND game_id=?",
                              (owner, preferred, vid, ids[1])).rowcount != 1:
                    raise RuntimeError("Reviewed version changed during recovery.")
            _record_audit(db, audit)
            if _snapshot(db) != expected:
                raise RuntimeError("Recovery would change records outside the reviewed operation.")
            _check(db)
            if storage_context is not None:
                _checked_scoped_target(storage_context, path, directory)
                storage_context.checked_operation_backup(backup)
                storage_context.checked_operation_backup(safety)
            editor_storage.validate_application_projection(storage_context, db, safety)
            db.commit()
            return MergeRecoveryResult(*ids, str(safety), audit[0], current.merge_audit_id)
        except BaseException:
            db.rollback()
            raise

