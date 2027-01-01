"""Confirmed selective restoration of a narrow, audited database-record deletion.

The original backup is read-only evidence, not a replacement database. Only
explicitly authorized disposable development libraries are supported.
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
from .logical_game_merge import _selected_rows, _with_audit
from .logical_game_merge_recovery import _check, _open_read, _paths
from .record_deletion import _preview, _projection, _IMPORT_FIELDS, _history_key, _import_history_digest
from .title_aliases import read_aliases
from .title_identity import game_title_keys
from .version_transfer import _checked_scoped_target, _json, _make_backup, _record_audit
from .version_transfer_preview import _snapshot, _state_token, _VERSION_TABLES, _norm


@dataclass(frozen=True)
class RecordRestorationPreview:
    database_path: str
    backup_path: str
    deletion_audit_id: str
    state_token: str
    original_state_token: str
    game_id: str
    original_games: tuple[tuple, ...]
    original_versions: tuple[tuple, ...]
    remaining_games: tuple[tuple, ...]
    remaining_versions: tuple[tuple, ...]
    detached_memberships: tuple[tuple, ...] = ()
    application_policy: bool = False
    detached_import_history: tuple[tuple, ...] = ()
    retained_artwork_history: tuple[tuple[str,str], ...] = ()
    retained_acquisition_history: tuple[tuple[str,str], ...] = ()

    @property
    def restored_version_ids(self):
        retained = {r[0] for r in self.remaining_versions}
        return tuple(r[0] for r in self.original_versions if r[0] not in retained)

    def as_text(self):
        lines = [
            "DELETED DATABASE RECORD RESTORATION — READ-ONLY REVIEW",
            f"Deletion audit: {self.deletion_audit_id}",
            f"Validated original backup: {self.backup_path}",
            f"Game: {self.original_games[0][1]} [{self.game_id}]",
            "Original versions and preferences to restore:",
        ]
        lines.extend(f"  {vid}: {platform} / {edition or 'base edition'}"
                     + (" (preferred)" if preferred else "")
                     + (" [restore missing record]" if vid in self.restored_version_ids else " [retained record]")
                     for vid, _, platform, edition, preferred in self.original_versions)
        lines.extend(("No whole-database replacement; unrelated rows remain unchanged.",
                      "No game files inspected or restored.",
                      "Explicit confirmation and a new validated safety backup are required."))
        return "\n".join(lines)


@dataclass(frozen=True)
class RecordRestorationResult:
    game_id: str
    restored_version_ids: tuple[str, ...]
    game_restored: bool
    backup_path: str
    audit_id: str
    deletion_audit_id: str


def _identity_candidates(db, game_id, title, scopes):
    """Conservative third-party identity evidence, not an equivalence decision."""
    keys = game_title_keys(title, scopes)
    matches = set()
    for gid, other_title in db.execute("SELECT id,title FROM games"):
        if gid == game_id:
            continue
        platforms = tuple(p for p, in db.execute(
            "SELECT platform FROM game_versions WHERE game_id=? ORDER BY id", (gid,)))
        if keys & game_title_keys(other_title, platforms):
            matches.add(("canonical", gid, other_title, platforms))
    for gid, name, scope in read_aliases(db):
        if gid == game_id or (scope and _norm(scope) not in {_norm(p) for p in scopes}):
            continue
        platforms = (scope,) if scope else tuple(p for p, in db.execute(
            "SELECT platform FROM game_versions WHERE game_id=? ORDER BY id", (gid,)))
        if keys & game_title_keys(name, platforms):
            matches.add(("alias", gid, name, scope, platforms))
    return matches


def _review(db, path, backup, audit_id):
    _check(db)
    if not editor_storage.validate_extension(db):
        raise ValueError("Deletion audit is missing.")
    row = db.execute("SELECT * FROM gam_editor_audit WHERE id=?", (audit_id,)).fetchone()
    if row is None or row[1] != "delete_library_records":
        raise ValueError("Choose an existing database-record deletion audit.")
    try:
        subjects = json.loads(row[2])
        old, new = json.loads(row[3]), json.loads(row[4])
        fields = {"game_id", "version_id", "replacement_preferred_version_id",
                  "pre_deletion_state_token", "backup_filename", "games", "game_versions"}
        if isinstance(old,dict) and "application_policy" in old:
            if old["application_policy"] is not True:
                raise ValueError
            fields.add("application_policy")
        if isinstance(old,dict) and "archive_policy" in old:
            if old.get("application_policy") is not True or old["archive_policy"] is not True:
                raise ValueError
            fields.add("archive_policy")
        if isinstance(old,dict) and "cancelled_artwork_jobs" in old:
            jobs=old["cancelled_artwork_jobs"]
            if (old.get("archive_policy") is not True or type(jobs) is not dict or not jobs
                    or any(not isinstance(vid,str) or not vid or not isinstance(jid,str)
                           or not re.fullmatch(r"[0-9a-f]{32}",jid) for vid,jid in jobs.items())
                    or len(set(jobs.values()))!=len(jobs)):
                raise ValueError
            fields.add("cancelled_artwork_jobs")
        if isinstance(old,dict) and "retained_artwork_history" in old:
            history = old["retained_artwork_history"]
            if (old.get("archive_policy") is not True or type(history) is not dict or not history
                    or any(not isinstance(vid,str) or not vid or not isinstance(digest,str)
                           or not re.fullmatch(r"[0-9a-f]{64}",digest) for vid,digest in history.items())):
                raise ValueError
            fields.add("retained_artwork_history")
        if isinstance(old,dict) and "retained_acquisition_history" in old:
            from .retained_acquisition_history import valid_history
            if old.get("archive_policy") is not True or not valid_history(old["retained_acquisition_history"]):
                raise ValueError
            fields.add("retained_acquisition_history")
        if isinstance(old, dict) and "detached_import_history_sha256" in old:
            if old.get("application_policy") is not True or not re.fullmatch(
                    r"[0-9a-f]{64}", old["detached_import_history_sha256"]):
                raise ValueError
            fields.add("detached_import_history_sha256")
        if (not isinstance(subjects, list) or len(subjects) != 1
                or not isinstance(subjects[0], str) or not subjects[0].strip()
                or not isinstance(old, dict) or not isinstance(new, dict)
                or set(old) != fields or set(new) != fields
                or any(old[k] != new[k] for k in fields - {"games", "game_versions"})):
            raise ValueError
        game_id = subjects[0]
        if old["game_id"] != game_id or old["backup_filename"] != backup.name:
            raise ValueError
        if not re.fullmatch(r"master_library\.pre_deletion\.[0-9a-f]{32}\.sqlite3", backup.name):
            raise ValueError
        token = old["pre_deletion_state_token"]
        if not re.fullmatch(r"[0-9a-f]{64}", token):
            raise ValueError
        for field in ("version_id", "replacement_preferred_version_id"):
            if old[field] is not None and (not isinstance(old[field], str) or not old[field].strip()):
                raise ValueError
    except (TypeError, ValueError, KeyError, IndexError) as exc:
        raise ValueError("Malformed or mismatched deletion audit/backup evidence.") from exc

    ids = (game_id,)
    with closing(_open_read(backup)) as original:
        _check(original)
        if _state_token(original) != token:
            raise ValueError("Original backup does not match deletion state token.")
        plan = _preview(original, backup, game_id, old["version_id"],
                        old["replacement_preferred_version_id"], old.get("application_policy",False), old.get("archive_policy",False))
        if not plan.eligible_for_further_review:
            raise ValueError("Original deletion policy cannot be validated.")
        expected_history = (_import_history_digest(plan.detached_import_history)
                            if plan.detached_import_history else None)
        if old.get("detached_import_history_sha256") != expected_history:
            raise ValueError("Imported catalog history does not match validated recovery evidence.")
        prior = _snapshot(original)
        deleted = _projection(prior, plan)
        for field in ("games", "game_versions"):
            if (_json(old[field]) != _json(_selected_rows(prior, ids)[field])
                    or _json(new[field]) != _json(_selected_rows(deleted, ids)[field])):
                raise ValueError("Deletion audit rows do not match validated backup projection.")
        # Only the original writer's declared editor extension is permitted.
        with closing(sqlite3.connect(":memory:")) as scratch:
            original.backup(scratch)
            scratch.execute("BEGIN")
            editor_storage.create_extension(scratch)
            expected_schema = _snapshot(scratch)[0]
        scopes = tuple(r[2] for r in plan.original_versions)
        title = plan.original_games[0][1]
        original_candidates = _identity_candidates(original, game_id, title, scopes)
        aliases = dict(plan.detached_import_history).get("game_title_aliases", ())
        alias_candidates = [(name, (scope,) if scope else scopes,
            _identity_candidates(original, game_id, name, (scope,) if scope else scopes))
            for _, _, name, scope, _ in aliases]

    current = _snapshot(db)
    if current[0] != expected_schema:
        raise ValueError("Library schema changed since deletion; separate restoration review required.")
    if _selected_rows(current, ids) != _selected_rows(deleted, ids):
        raise ValueError("Selected game rows changed since deletion; restoration blocked.")
    retained = {r[0] for r in plan.remaining_versions}
    removed = {r[0] for r in plan.original_versions} - retained
    artwork_history = old.get("retained_artwork_history",{})
    acquisition_history = old.get("retained_acquisition_history",{})
    if not (set(artwork_history) | set(old.get("cancelled_artwork_jobs",{})) | set(acquisition_history)) <= removed:
        raise ValueError("Retained acquisition or artwork history references an unrelated version")
    tables = dict(current[1])
    if any(r[0] in removed for r in tables["game_versions"]):
        raise ValueError("A removed version ID has been reused; restoration blocked.")
    prior_audits = {r[0]: r for r in dict(prior[1]).get("gam_editor_audit", ())}
    audits = {r[0]: r for r in tables["gam_editor_audit"]}
    if any(audits.get(k) != v for k, v in prior_audits.items()):
        raise ValueError("Prior audit evidence was changed or removed.")
    if audit_id in prior_audits:
        raise ValueError("Deletion audit already exists in original backup.")
    for aid, item in audits.items():
        if aid == audit_id or aid in prior_audits:
            continue
        subjects = json.loads(item[2])
        if not isinstance(subjects, list) or not subjects or any(
                not isinstance(gid, str) or not gid.strip() for gid in subjects):
            raise ValueError("Invalid subsequent audit evidence.")
        if game_id in subjects:
            raise ValueError("Later editor history involves the deleted identity; restoration blocked.")
    # Include missing IDs as well as surviving versions; a legacy reference
    # need not have an enforced foreign key. Never overwrite new attachments.
    all_versions = tuple(r[0] for r in plan.original_versions if not plan.application_policy or r[0] in removed)
    marks = ",".join("?" for _ in all_versions)
    def affected(table, predicate, args):
        return table in tables and db.execute(
            f'SELECT 1 FROM "{table}" WHERE {predicate} LIMIT 1', args
        ).fetchone() is not None
    for table in _VERSION_TABLES:
        if affected(table, f"version_id IN ({marks})", all_versions):
            raise ValueError(f"New {table} history requires separate restoration review.")
    import_predicate = f"version_id IN ({marks})" if plan.application_policy and plan.version_id is not None else f"game_id=? OR version_id IN ({marks})"
    import_args = all_versions if plan.application_policy and plan.version_id is not None else (game_id,*all_versions)
    if affected("spreadsheet_import_rows", import_predicate, import_args):
        raise ValueError("New import history requires separate restoration review.")
    if (affected("game_title_aliases", "game_id=?", ids)
            or affected("gam_editor_separate", "game_a=? OR game_b=?", ids + ids)
            or affected("gam_editor_deferred_subjects", "game_id=?", ids)):
        raise ValueError("New identity or reconciliation history requires separate restoration review.")
    # Preexisting candidate evidence was already present before deletion. Do not
    # misclassify an exact inverse as a new conflict, but refuse new candidates.
    if _identity_candidates(db, game_id, title, scopes) - original_candidates:
        raise ValueError("New competing canonical or alias identity; restoration blocked.")
    for name, alias_scopes, prior_candidates in alias_candidates:
        if _identity_candidates(db, game_id, name, alias_scopes) - prior_candidates:
            raise ValueError("New competing source alias identity; restoration blocked.")
    for _, _, name, scope, _ in aliases:
        if affected("game_title_aliases", "source_title=? COLLATE NOCASE AND platform=? COLLATE NOCASE", (name,scope)):
            raise ValueError("Source alias has been reused; restoration blocked.")
    if plan.detached_memberships:
        from .user_collections import list_collections
        if not {cid for cid,_ in plan.detached_memberships} <= {cid for cid,_ in list_collections(db)}:
            raise ValueError("Original collection no longer exists; separate restoration review required.")
        if any(row in tables.get("gam_user_collection_members", ()) for row in plan.detached_memberships):
            raise ValueError("Collection membership changed since removal.")
    for table, detached in plan.detached_import_history:
        for row in detached:
            predicate, args = _history_key(table, row)
            if affected(table, predicate, args):
                raise ValueError("Imported evidence identity has been reused; restoration blocked.")
    return RecordRestorationPreview(str(path), str(backup), audit_id, _state_token(db),
                                    token, game_id, plan.original_games,
                                    plan.original_versions, plan.remaining_games,
                                    plan.remaining_versions, plan.detached_memberships, plan.application_policy,
                                    plan.detached_import_history, tuple(sorted(artwork_history.items())),
                                    tuple(sorted(acquisition_history.items())))


def preview_record_restoration(database_path, original_backup_path, deletion_audit_id):
    path, backup = _paths(database_path, original_backup_path)
    if not isinstance(deletion_audit_id, str) or not deletion_audit_id.strip():
        raise ValueError("An explicit deletion audit ID is required.")
    with closing(_open_read(path)) as db:
        return _review(db, path, backup, deletion_audit_id)


def _inverse(snapshot, plan):
    schema, tables = snapshot
    rows = dict(tables)
    rows["games"] = tuple(sorted((*[r for r in rows["games"] if r[0] != plan.game_id],
                                  *plan.original_games), key=repr))
    rows["game_versions"] = tuple(sorted((*[r for r in rows["game_versions"] if r[1] != plan.game_id],
                                          *plan.original_versions), key=repr))
    if plan.detached_memberships:
        rows["gam_user_collection_members"] = tuple(sorted((*rows["gam_user_collection_members"],*plan.detached_memberships),key=repr))
    for table, detached in plan.detached_import_history:
        rows[table] = tuple(sorted((*rows[table], *detached), key=repr))
    return schema, tuple((name, rows[name]) for name, _ in tables)


@editor_storage.scoped_write("recovery")
def execute_record_restoration(database_path, backup_directory, preview, *,
                               confirmed=False, development_mode=False, storage_context=None):
    if confirmed is not True or development_mode is not True:
        raise PermissionError("Restoration requires explicit confirmation and development mode.")
    if not isinstance(preview, RecordRestorationPreview):
        raise TypeError("An explicit record restoration preview is required.")
    if preview.application_policy:
        from .application_title_storage import ApplicationTitleStorage
        if type(storage_context) is not ApplicationTitleStorage:
            raise PermissionError("Relationship-aware restoration requires application-owned storage")
    _checked_scoped_target(storage_context, database_path, backup_directory)
    if storage_context is not None:
        storage_context.checked_operation_backup(Path(preview.backup_path))
    path, backup = _paths(database_path, preview.backup_path)
    if str(path) != preview.database_path:
        raise ValueError("Restoration preview belongs to a different library.")
    directory = Path(backup_directory).expanduser().resolve()
    if directory in {path, backup}:
        raise ValueError("Restoration backup directory cannot be a library file.")
    _checked_scoped_target(storage_context, path, directory)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=10)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        try:
            db.execute("BEGIN IMMEDIATE")
            if storage_context is not None:
                storage_context.checked_operation_backup(backup)
            current = _review(db, path, backup, preview.deletion_audit_id)
            if storage_context is not None:
                storage_context.checked_operation_backup(backup)
            if current != preview:
                raise ValueError("Library changed since restoration review; preview again.")
            before = _snapshot(db)
            safety = _make_backup(path, directory, current.state_token, operation="recovery",
                                  **({} if storage_context is None else {"storage_context": storage_context}))
            projected = _inverse(before, current)
            ids = (current.game_id,)
            meta = {"deletion_audit_id": current.deletion_audit_id,
                    "original_backup_filename": backup.name,
                    "recovery_backup_filename": safety.name,
                    "pre_recovery_state_token": current.state_token}
            audit = (uuid4().hex, "restore_library_records", _json(ids),
                     _json({**meta, **_selected_rows(before, ids)}),
                     _json({**meta, **_selected_rows(projected, ids)}),
                     datetime.now(timezone.utc).isoformat())
            expected = _with_audit(projected, audit)
            if not current.remaining_games:
                if db.execute("INSERT INTO games VALUES (?,?)", current.original_games[0]).rowcount != 1:
                    raise RuntimeError("Reviewed game restoration failed.")
            else:
                expected_preferred = sum(r[4] for r in current.remaining_versions)
                if db.execute("UPDATE game_versions SET is_preferred=0 WHERE game_id=? AND is_preferred=1",
                              ids).rowcount != expected_preferred:
                    raise RuntimeError("Reviewed retained preference changed.")
            restored = set(current.restored_version_ids)
            for row in current.original_versions:
                vid, owner, _, _, preferred = row
                if vid in restored:
                    if db.execute("INSERT INTO game_versions VALUES (?,?,?,?,?)", row).rowcount != 1:
                        raise RuntimeError("Reviewed version restoration failed.")
                elif db.execute("UPDATE game_versions SET is_preferred=? WHERE id=? AND game_id=?",
                                (preferred, vid, owner)).rowcount != 1:
                    raise RuntimeError("Reviewed retained version changed.")
            for cid,gid in current.detached_memberships:
                db.execute("INSERT INTO gam_user_collection_members VALUES (?,?)",(cid,gid))
            for table, detached in current.detached_import_history:
                marks = ",".join("?" for _ in _IMPORT_FIELDS[table])
                for row in detached:
                    if db.execute(f'INSERT INTO "{table}" VALUES ({marks})', row).rowcount != 1:
                        raise RuntimeError("Reviewed imported evidence restoration failed.")
            _record_audit(db, audit)
            if _snapshot(db) != expected:
                raise RuntimeError("Restoration would change records outside the reviewed operation.")
            _check(db)
            if storage_context is not None:
                _checked_scoped_target(storage_context, path, directory)
                storage_context.checked_operation_backup(backup)
                storage_context.checked_operation_backup(safety)
            if current.retained_artwork_history or current.retained_acquisition_history:
                storage_context.validate_projection(db,safety,
                    artwork_history=dict(current.retained_artwork_history),
                    acquisition_history=dict(current.retained_acquisition_history),
                    restore_artwork_ids=current.restored_version_ids)
            else:
                editor_storage.validate_application_projection(storage_context, db, safety)
            db.commit()
            return RecordRestorationResult(current.game_id, current.restored_version_ids,
                                           not current.remaining_games, str(safety),
                                           audit[0], current.deletion_audit_id)
        except BaseException:
            db.rollback()
            raise

