"""Selective inverse of explicit duplicate-version consolidation.

Validate the original consolidation policy and exact backup/audit evidence.
Restore retired game and version IDs without replacing unrelated records.
Only explicitly authorized disposable development libraries are supported.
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
from .duplicate_version_merge import _choices, _review, _project
from .logical_game_merge import _selected_rows, _with_audit
from .logical_game_merge_recovery import _check, _open_read, _paths, _inverse
from .title_aliases import read_aliases
from .title_identity import game_title_keys
from .version_transfer import _checked_scoped_target, _json, _make_backup, _record_audit
from .version_transfer_preview import _snapshot, _state_token, _norm, _VERSION_TABLES


@dataclass(frozen=True)
class DuplicateRecoveryPreview:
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
    restored_version_ids: tuple[str, ...]

    def as_text(self):
        lines = ["DUPLICATE CONSOLIDATION RECOVERY — READ-ONLY REVIEW",
                 f"Original consolidation audit: {self.merge_audit_id}",
                 f"Validated original backup: {self.backup_path}",
                 f"Restore original game ID: {self.retired_game_id}",
                 f"Preserve survivor ID: {self.survivor_game_id}",
                 "Original versions, owners, edition labels and preferences:"]
        lines.extend(f"  {vid}: {gid} / {platform} / {edition or '(unspecified edition)'}"
                     + ("; preferred" if preferred else "")
                     + ("; restore retired record" if vid in self.restored_version_ids else "; retain existing record")
                     for vid, gid, platform, edition, preferred in self.original_versions)
        lines.extend(("Preserve unrelated changes and retained-version attachments.",
                      "No whole-database replacement; no files inspected or restored.",
                      "No write performed. Explicit confirmation and a validated safety backup required."))
        return "\n".join(lines)


@dataclass(frozen=True)
class DuplicateRecoveryResult:
    restored_game_id: str
    survivor_game_id: str
    restored_version_ids: tuple[str, ...]
    backup_path: str
    audit_id: str
    merge_audit_id: str


def _recovery_review(db, path, backup, audit_id):
    _check(db)
    if not editor_storage.validate_extension(db):
        raise ValueError("Consolidation audit is missing.")
    row = db.execute("SELECT * FROM gam_editor_audit WHERE id=?", (audit_id,)).fetchone()
    if row is None or row[1] != "merge_duplicate_versions":
        raise ValueError("Choose an existing duplicate-consolidation audit.")
    try:
        subjects = json.loads(row[2])
        old, new = json.loads(row[3]), json.loads(row[4])
        fields = {"retired_game_id", "survivor_game_id", "retained_choices",
                  "retired_version_ids", "preferred_version_id", "pre_merge_state_token",
                  "backup_filename", "games", "game_versions"}
        if (not isinstance(subjects, list) or len(subjects) != 2
                or any(not isinstance(x, str) or not x.strip() for x in subjects)
                or subjects[0] == subjects[1]
                or not isinstance(old, dict) or not isinstance(new, dict)
                or set(old) != fields or set(new) != fields):
            raise ValueError
        ids = tuple(subjects)
        if (any(_json(old[k]) != _json(new[k]) for k in fields - {"games", "game_versions"})
                or (old["retired_game_id"], old["survivor_game_id"]) != ids
                or old["backup_filename"] != backup.name
                or not re.fullmatch(r"master_library\.pre_merge\.[0-9a-f]{32}\.sqlite3", backup.name)):
            raise ValueError
        token = old["pre_merge_state_token"]
        if not re.fullmatch(r"[0-9a-f]{64}", token):
            raise ValueError
        choices = _choices(old["retained_choices"])
        if _json(choices) != _json(old["retained_choices"]):
            raise ValueError
        preferred = old["preferred_version_id"]
        if not isinstance(preferred, str) or not preferred.strip():
            raise ValueError
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        raise ValueError("Malformed or mismatched duplicate consolidation audit/backup evidence.") from exc

    with closing(_open_read(backup)) as original:
        _check(original)
        if _state_token(original) != token:
            raise ValueError("Original backup does not match consolidation state token.")
        plan = _review(original, backup, ids, preferred, choices)
        if not plan.eligible_for_further_review:
            raise ValueError("Original duplicate consolidation policy cannot be validated.")
        if _json(plan.retired_version_ids) != _json(old["retired_version_ids"]):
            raise ValueError("Retired version IDs do not match validated original choices.")
        prior = _snapshot(original)
        merged = _project(prior, plan)
        for field in ("games", "game_versions"):
            if (_json(old[field]) != _json(_selected_rows(prior, ids)[field])
                    or _json(new[field]) != _json(_selected_rows(merged, ids)[field])):
                raise ValueError("Consolidation audit rows do not match validated backup projection.")
        with closing(sqlite3.connect(":memory:")) as scratch:
            original.backup(scratch)
            scratch.execute("BEGIN")
            editor_storage.create_extension(scratch)
            expected_schema = _snapshot(scratch)[0]

    current = _snapshot(db)
    if current[0] != expected_schema:
        raise ValueError("Library schema changed since consolidation; separate recovery review required.")
    if _selected_rows(current, ids) != _selected_rows(merged, ids):
        raise ValueError("Consolidated game or version rows changed since consolidation.")
    tables = dict(current[1])
    retired = set(plan.retired_version_ids)
    if retired & {r[0] for r in tables["game_versions"]}:
        raise ValueError("A retired version ID has been reused; recovery blocked.")
    prior_audits = {r[0]: r for r in dict(prior[1]).get("gam_editor_audit", ())}
    actual_audits = {r[0]: r for r in tables["gam_editor_audit"]}
    if audit_id in prior_audits or any(actual_audits.get(k) != v for k, v in prior_audits.items()):
        raise ValueError("Prior audit evidence was changed or removed.")
    for aid, item in actual_audits.items():
        if aid == audit_id or aid in prior_audits:
            continue
        subjects = json.loads(item[2])
        if not isinstance(subjects, list) or not subjects or any(
                not isinstance(gid, str) or not gid.strip() for gid in subjects):
            raise ValueError("Invalid subsequent audit evidence.")
        if set(subjects) & set(ids):
            raise ValueError("Later editor history involves the consolidated identities; recovery blocked.")

    def affected(table, predicate, args):
        return table in tables and db.execute(
            f'SELECT 1 FROM "{table}" WHERE {predicate} LIMIT 1', args).fetchone() is not None
    retired_ids = plan.retired_version_ids
    retired_predicate = "version_id IN (" + ",".join("?" for _ in retired_ids) + ")"
    if any(affected(table, retired_predicate, retired_ids) for table in _VERSION_TABLES):
        raise ValueError("New dependent records refer to retired versions; recovery blocked.")
    original_ids = tuple(r[0] for r in old["game_versions"])
    owned = "version_id IN (" + ",".join("?" for _ in original_ids) + ")"
    if any(affected(table, owned, original_ids) for table in
           ("archive_package_members", "gam_package_source_bindings")):
        raise ValueError("New package history requires separate recovery review.")
    if affected("spreadsheet_import_rows", "game_id IN (?,?) OR " + owned, (*ids, *original_ids)):
        raise ValueError("New import history requires separate recovery review.")
    if (affected("game_title_aliases", "game_id IN (?,?)", ids)
            or affected("gam_editor_separate", "game_a IN (?,?) OR game_b IN (?,?)", ids + ids)
            or affected("gam_editor_deferred_subjects", "game_id IN (?,?)", ids)):
        raise ValueError("New identity or reconciliation history requires separate recovery review.")
    scopes = [r[2] for r in old["game_versions"]]
    keys = game_title_keys(plan.merge.survivor.title, scopes)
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
    return DuplicateRecoveryPreview(str(path), str(backup), audit_id, _state_token(db), token,
        *ids, tuple(map(tuple, old["games"])), tuple(map(tuple, old["game_versions"])),
        tuple(map(tuple, new["games"])), tuple(map(tuple, new["game_versions"])), retired_ids)


def preview_duplicate_recovery(database_path, original_backup_path, merge_audit_id):
    path, backup = _paths(database_path, original_backup_path)
    if not isinstance(merge_audit_id, str) or not merge_audit_id.strip():
        raise ValueError("An explicit consolidation audit ID is required.")
    with closing(_open_read(path)) as db:
        return _recovery_review(db, path, backup, merge_audit_id)


@editor_storage.scoped_write("recovery")
def execute_duplicate_recovery(database_path, backup_directory, preview, *,
                               confirmed=False, development_mode=False, storage_context=None):
    if confirmed is not True or development_mode is not True:
        raise PermissionError("Duplicate recovery requires explicit confirmation and development mode.")
    if not isinstance(preview, DuplicateRecoveryPreview):
        raise TypeError("An explicit duplicate recovery preview is required.")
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
            current = _recovery_review(db, path, backup, preview.merge_audit_id)
            if storage_context is not None:
                storage_context.checked_operation_backup(backup)
            if current != preview:
                raise ValueError("Library changed since duplicate recovery review; preview again.")
            before = _snapshot(db)
            safety = _make_backup(path, directory, current.state_token, operation="recovery",
                                  **({} if storage_context is None else {"storage_context": storage_context}))
            projected = _inverse(before, current)
            ids = (current.retired_game_id, current.survivor_game_id)
            meta = {"merge_audit_id": current.merge_audit_id,
                    "original_backup_filename": backup.name,
                    "recovery_backup_filename": safety.name,
                    "pre_recovery_state_token": current.state_token,
                    "restored_version_ids": current.restored_version_ids}
            audit = (uuid4().hex, "recover_duplicate_version_merge", _json(ids),
                     _json({**meta, **_selected_rows(before, ids)}),
                     _json({**meta, **_selected_rows(projected, ids)}),
                     datetime.now(timezone.utc).isoformat())
            expected = _with_audit(projected, audit)
            if db.execute("INSERT INTO games VALUES (?,?)",
                          next(r for r in current.original_games if r[0] == ids[0])).rowcount != 1:
                raise RuntimeError("Reviewed game could not be restored.")
            if db.execute("UPDATE game_versions SET is_preferred=0 WHERE game_id=? AND is_preferred=1",
                          (ids[1],)).rowcount != 1:
                raise RuntimeError("Reviewed preferred version changed.")
            restored = set(current.restored_version_ids)
            for row in current.original_versions:
                vid, owner, _, _, preferred = row
                if vid in restored:
                    changed = db.execute("INSERT INTO game_versions VALUES (?,?,?,?,?)", row).rowcount
                else:
                    changed = db.execute("UPDATE game_versions SET game_id=?,is_preferred=? WHERE id=? AND game_id=?",
                                         (owner, preferred, vid, ids[1])).rowcount
                if changed != 1:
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
            return DuplicateRecoveryResult(*ids, current.restored_version_ids, str(safety), audit[0], current.merge_audit_id)
        except BaseException:
            db.rollback()
            raise

