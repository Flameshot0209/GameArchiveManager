"""Explicit database-record deletion with recoverable identities, development only.

The first supported subset has no affected history or attachments. This service
does not delete game files, edit source spreadsheets, or expose a GUI action.
The exact deleted rows and original preference remain in a validated backup and
append-only audit. The separate record_restoration service validates this evidence.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import json
from hashlib import sha256
from pathlib import Path
import sqlite3
from uuid import uuid4

from . import editor_storage
from .logical_game_merge import _selected_rows, _with_audit
from .logical_game_merge_recovery import _check
from .title_identity import game_title_keys
from .version_transfer import _checked_scoped_target, _json, _make_backup, _record_audit, _verify_extension_creation
from .version_transfer_preview import (
    TransferBlocker, TransferDependency, _KNOWN_TABLES, _VERSION_TABLES,
    _snapshot, _state_token,
)


@dataclass(frozen=True)
class RecordDeletionPreview:
    database_path: str
    game_id: str
    version_id: str | None
    replacement_preferred_version_id: str | None
    original_games: tuple[tuple, ...]
    original_versions: tuple[tuple, ...]
    remaining_games: tuple[tuple, ...]
    remaining_versions: tuple[tuple, ...]
    dependencies: tuple[TransferDependency, ...]
    blockers: tuple[TransferBlocker, ...]
    state_token: str
    application_policy: bool = False
    detached_memberships: tuple[tuple, ...] = ()
    detached_import_history: tuple[tuple, ...] = ()
    archive_policy: bool = False

    @property
    def eligible_for_further_review(self):
        return not self.blockers

    def as_text(self):
        lines = [
            "DATABASE RECORD REMOVAL — READ-ONLY REVIEW",
            f"Game: {self.original_games[0][1]} [{self.game_id}]",
            f"Scope: {'whole logical game' if self.version_id is None else 'one console version'}",
            "Rows to remove (original stable IDs retained in recovery evidence):",
        ]
        remaining = {row[0] for row in self.remaining_versions}
        lines.extend(f"  {vid}: {platform} / {edition or 'base edition'}"
                     + (" (preferred)" if preferred else "")
                     for vid, _, platform, edition, preferred in self.original_versions
                     if vid not in remaining)
        lines.append("Retained console versions and proposed preferences:")
        lines.extend(f"  {vid}: {platform} / {edition or 'base edition'}"
                     + (" (preferred)" if preferred else "")
                     for vid, _, platform, edition, preferred in self.remaining_versions)
        lines.append("Related database records (no files inspected):")
        lines.extend(f"  {d.table}: {'module absent' if d.records is None else d.records}"
                     for d in self.dependencies)
        if self.detached_import_history:
            lines.append("Catalog and registration evidence to retain in validated recovery backup:")
            lines.extend(f"  {table}: {len(rows)} record(s)" for table, rows in self.detached_import_history)
        lines.append("Blockers:")
        lines.extend(f"  {b.message}" for b in self.blockers)
        if not self.blockers:
            lines.append("  No known blocker in the limited planning subset.")
        lines.extend(("No game files, source spreadsheets or database records changed by this review.",
                      "Explicit confirmation, a validated backup, audit and transaction are required.",
                      "Original IDs and rows are retained for separately reviewed selective restoration."))
        return "\n".join(lines)


@dataclass(frozen=True)
class RecordDeletionResult:
    game_id: str
    removed_version_ids: tuple[str, ...]
    game_removed: bool
    backup_path: str
    audit_id: str


# Original import-only removal remains backward-compatible. An explicit archive
# policy may also detach exact registration evidence without touching files.
_IMPORT_FIELDS = {
    "physical_copies": ("version_id", "owner", "quantity"),
    "game_title_aliases": ("id", "game_id", "source_title", "platform", "created_at"),
    "digital_records": ("version_id", "origin", "file_path", "size_bytes", "sha256",
                        "verified_at", "archived_at", "hash_matched"),
    "digital_events": ("event_id", "version_id", "origin", "recorded_at", "file_path",
                       "size_bytes", "sha256", "hash_matched"),
    "digital_file_manifests": ("version_id","manifest_json","manifest_sha256"),
    "existing_archive_locations": ("version_id","volume_id","relative_path","file_id","size_bytes",
                                   "sha256","modified_token","package_id","reason","expected_sha256"),
    "spreadsheet_import_rows": ("source_sha256", "worksheet", "source_row", "game_id",
                                "version_id", "action", "archival_intent", "original_status",
                                "source_file", "title_snapshot", "platform_snapshot", "linked_record",
                                "vimms_search", "size_confidence", "covered_games", "covered_count",
                                "archive_package", "raw_cells_json", "imported_at"),
}
_IMPORT_KEYS = {"physical_copies": 2, "digital_records": 1, "digital_events": 1, "spreadsheet_import_rows": 3,
                "digital_file_manifests": 1, "existing_archive_locations": 1, "game_title_aliases": 1}


def _import_history_digest(history):
    return sha256(_json(history).encode("utf-8")).hexdigest()


def _history_key(table, row):
    count = _IMPORT_KEYS[table]
    return " AND ".join(f'"{field}"=?' for field in _IMPORT_FIELDS[table][:count]), row[:count]


def _detachable_import_history(db, table_names, removed_ids, game_id, whole, archive_policy=False):
    marks = ",".join("?" for _ in removed_ids)
    result = []
    for table, fields in _IMPORT_FIELDS.items():
        if table not in table_names or (table in ("digital_file_manifests","existing_archive_locations","physical_copies") and not archive_policy):
            continue
        predicate = f"version_id IN ({marks})"
        args = removed_ids
        if table == "game_title_aliases":
            if not archive_policy or not whole:
                continue
            predicate, args = "game_id=?", (game_id,)
        if table == "spreadsheet_import_rows" and whole:
            predicate = "game_id=? OR " + predicate
            args = (game_id, *args)
        rows = tuple(sorted(db.execute(f'SELECT * FROM "{table}" WHERE {predicate}', args), key=repr))
        if not rows:
            continue
        if tuple(r[1] for r in db.execute(f'PRAGMA table_info("{table}")')) != fields:
            continue  # Retain the normal dependency blocker for unfamiliar schema.
        if table == "game_title_aliases":
            from .title_aliases import validate_alias_schema
            allowed = validate_alias_schema(db) and all(
                isinstance(r[0], str) and bool(r[0]) and r[1] == game_id
                and isinstance(r[2], str) and bool(r[2].strip())
                and isinstance(r[3], str) and isinstance(r[4], str) and bool(r[4])
                for r in rows)
        elif table == "physical_copies":
            # A physical holding is catalog metadata only. Preserve the exact
            # owner, quantity and stable version ID in the reviewed backup.
            allowed = archive_policy and all(
                isinstance(r[1], str) and bool(r[1]) and r[1] == r[1].strip()
                and type(r[2]) is int and r[2] > 0 for r in rows)
        elif table == "digital_records":
            allowed = all(r[1] == "imported" and all(value is None for value in r[2:]) for r in rows)
        elif table == "digital_events":
            allowed = all(r[2] == "imported" and all(value is None for value in r[4:]) for r in rows)
        elif table == "digital_file_manifests":
            from .digital import DigitalArchive
            allowed = archive_policy and DigitalArchive._manifest_table(db)
        elif table == "existing_archive_locations":
            from .existing_archive import _table
            allowed = archive_policy and _table(db) and all(r[7] is None for r in rows)
        else:
            allowed = all(r[3] == game_id and r[4] in removed_ids for r in rows)
        if archive_policy and table in ("digital_records","digital_events"):
            import re
            def valid(row):
                if table == "digital_records":
                    _,origin,path,size,digest,when,_,matched = row
                else:
                    _,_,origin,when,path,size,digest,matched = row
                if origin == "imported":
                    return all(v is None for v in (path,size,digest,matched)) and (table=="digital_events" or when is None)
                return (origin=="application" and isinstance(path,str) and bool(path)
                        and type(size) is int and size>0 and isinstance(digest,str)
                        and re.fullmatch(r"[0-9a-fA-F]{64}",digest) is not None
                        and isinstance(when,str) and bool(when) and matched in (None,0,1))
            allowed = all(valid(r) for r in rows)
        if allowed:
            result.append((table, rows))
    return tuple(result)


def _valid_basic_editor_history(operation, subjects, old, new):
    """Allow only historical single-game title/alias operations, not merges or decisions."""
    if operation not in ("rename", "add_alias") or len(subjects) != 1:
        return False
    try:
        import re
        before, after = json.loads(old), json.loads(new)
        if type(before) is not dict or type(after) is not dict:
            return False
        def text(value, *, empty=False):
            return isinstance(value, str) and chr(0) not in value and (empty or bool(value.strip()))
        if operation == "add_alias":
            return (before == {} and set(after) == {"source_title", "platform"}
                    and text(after["source_title"]) and text(after["platform"], empty=True))
        if (set(before) != {"title"} or set(after) not in (
                {"title", "remember_old_title"}, {"title", "remember_old_title", "linked_artwork"})
                or not text(before["title"]) or not text(after["title"])
                or before["title"] == after["title"] or type(after["remember_old_title"]) is not bool):
            return False
        if "linked_artwork" not in after:
            return True
        history = after["linked_artwork"]
        if after["remember_old_title"] is not True or type(history) is not list or not history:
            return False
        seen = set()
        for row in history:
            if (type(row) is not dict or set(row) != {"version", "revision", "image_sha256",
                    "source_sha256", "source_label", "recorded_at"} or type(row["revision"]) is not int
                    or row["revision"] < 1 or not text(row["source_label"]) or not text(row["recorded_at"])
                    or any(not isinstance(row[k],str) or not re.fullmatch(r"[0-9a-f]{64}",row[k])
                           for k in ("image_sha256","source_sha256"))):
                return False
            version = row["version"]
            if (type(version) is not dict or set(version) != {"version_id","game_id","title","platform","edition"}
                    or version["game_id"] != subjects[0] or not text(version["version_id"])
                    or version["version_id"] in seen or not text(version["title"])
                    or not text(version["platform"]) or not text(version["edition"],empty=True)):
                return False
            seen.add(version["version_id"])
        return True
    except (ValueError, TypeError, KeyError):
        return False


def _preview(db, path, game_id, version_id, replacement, application_policy=False, archive_policy=False):
    _check(db)
    blockers, dependencies = [], []

    def block(code, message):
        blockers.append(TransferBlocker(code, message))

    snapshot = _snapshot(db)
    schema, tables = snapshot
    table_names = {name for kind, name, _, _ in schema if kind == "table" and not name.startswith("sqlite_")}
    unknown = table_names - _KNOWN_TABLES
    if unknown:
        block("unknown_tables", "Unreviewed library tables: " + ", ".join(sorted(unknown)))
    if any(kind == "view" or (kind == "trigger" and name not in {
            "gam_package_binding_no_update", "gam_package_binding_no_delete"})
            for kind, name, _, _ in schema):
        block("unknown_schema", "Unreviewed views or triggers require separate review.")
    selected = _selected_rows(snapshot, (game_id,))
    games, versions = tuple(selected["games"]), tuple(selected["game_versions"])
    if len(games) != 1:
        raise ValueError("Selected logical game no longer exists.")
    if not isinstance(games[0][1], str) or not games[0][1].strip():
        raise ValueError("Invalid stored game title.")
    if not versions or sum(row[4] == 1 for row in versions) != 1 or any(
            not isinstance(row[0], str) or not row[0].strip()
            or not isinstance(row[2], str) or not row[2].strip()
            or not isinstance(row[3], str) or type(row[4]) is not int or row[4] not in (0, 1)
            for row in versions):
        raise ValueError("Invalid stored version identity or preference.")
    if version_id is not None and version_id not in {r[0] for r in versions}:
        raise ValueError("Selected version does not belong to the selected game.")
    removed = tuple(r for r in versions if version_id is None or r[0] == version_id)
    remaining = tuple(r for r in versions if r not in removed)
    if version_id is None:
        if replacement is not None:
            block("unexpected_preference", "Whole-game removal has no replacement preference.")
    elif not remaining:
        block("last_version", "Select whole-game removal to remove the last version.")
    elif any(r[4] for r in removed):
        if replacement not in {r[0] for r in remaining}:
            block("preferred_required", "Choose an explicit retained version as preferred.")
        else:
            remaining = tuple((*r[:4], int(r[0] == replacement)) for r in remaining)
    elif replacement is not None:
        block("unexpected_preference", "Removing a non-preferred version must preserve the current preference.")
    if remaining and game_title_keys(games[0][1], (r[2] for r in versions)) != game_title_keys(
            games[0][1], (r[2] for r in remaining)):
        block("title_context", "Removal would change trusted canonical title keys.")

    history = (_detachable_import_history(db, table_names, tuple(r[0] for r in removed),
                                           game_id, version_id is None, archive_policy) if application_policy else ())
    detachable = {table for table, _ in history}
    # Exact imported rows are retained in the checked backup and authenticated
    # by the audit token. All other dependencies remain blockers.
    def count(table, predicate, args, *, preserve=False):
        n = None if table not in table_names else db.execute(
            f'SELECT COUNT(*) FROM "{table}" WHERE {predicate}', args).fetchone()[0]
        dependencies.append(TransferDependency(table, game_id, n))
        if n and not preserve:
            block("dependent_" + table, f"{table} contains {n} related records; removal blocked.")
    owned = "version_id IN (SELECT id FROM game_versions WHERE game_id=?)"
    scoped = application_policy and version_id is not None
    for table in _VERSION_TABLES:
        count(table, "version_id=?" if scoped else owned, (version_id if scoped else game_id,),
              preserve=table in detachable)
    if scoped:
        count("spreadsheet_import_rows", "version_id=?", (version_id,), preserve="spreadsheet_import_rows" in detachable)
    else:
        count("spreadsheet_import_rows", "game_id=? OR " + owned, (game_id, game_id),
              preserve="spreadsheet_import_rows" in detachable)
    count("game_title_aliases", "game_id=?", (game_id,), preserve="game_title_aliases" in detachable)
    count("gam_editor_separate", "game_a=? OR game_b=?", (game_id, game_id))
    count("gam_editor_deferred_subjects", "game_id=?", (game_id,))
    count("gam_user_collection_members", "game_id=?", (game_id,), preserve=application_policy)
    detached = (tuple(r for r in dict(tables).get("gam_user_collection_members", ()) if r[1]==game_id)
                if application_policy and version_id is None else ())
    audit_count = None
    if "gam_editor_audit" in table_names:
        audit_count = 0
        from .manual_library import valid_manual_history
        protected_audits = 0
        for operation, subjects, old, new in db.execute("SELECT operation,game_ids_json,before_json,after_json FROM gam_editor_audit"):
            parsed = json.loads(subjects)
            if not isinstance(parsed, list) or not parsed or any(
                    not isinstance(gid, str) or not gid.strip() for gid in parsed):
                raise ValueError("Invalid saved audit subjects; review required.")
            audit_count += game_id in parsed
            protected_audits += game_id in parsed and not (
                valid_manual_history(operation,parsed,old,new)
                or (archive_policy and _valid_basic_editor_history(operation, parsed, old, new)))
        if protected_audits:
            block("audit_history", "Existing identity-changing editor history involves this identity; removal blocked.")
    dependencies.append(TransferDependency("gam_editor_audit", game_id, audit_count))
    return RecordDeletionPreview(
        str(path), game_id, version_id, replacement, games, versions,
        games if version_id is not None else (), remaining, tuple(dependencies),
        tuple(blockers), _state_token(db), application_policy, detached, history, archive_policy,
    )


def preview_record_deletion(database_path, game_id, *, version_id=None,
                            replacement_preferred_version_id=None, application_policy=False, archive_policy=False):
    if type(application_policy) is not bool or type(archive_policy) is not bool or (archive_policy and not application_policy):
        raise TypeError("Explicit removal policy required")
    for value in (game_id, version_id, replacement_preferred_version_id):
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError("Choose explicit saved IDs.")
    if game_id is None:
        raise ValueError("Choose an explicit saved game ID.")
    path = Path(database_path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("Record removal review requires an existing library.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        return _preview(db, path, game_id, version_id, replacement_preferred_version_id, application_policy, archive_policy)


def _projection(snapshot, plan):
    schema, tables = snapshot
    rows = dict(tables)
    rows["games"] = tuple(sorted((*[r for r in rows["games"] if r[0] != plan.game_id],
                                  *plan.remaining_games), key=repr))
    rows["game_versions"] = tuple(sorted((*[r for r in rows["game_versions"] if r[1] != plan.game_id],
                                          *plan.remaining_versions), key=repr))
    if plan.detached_memberships:
        rows["gam_user_collection_members"] = tuple(r for r in rows["gam_user_collection_members"] if r not in plan.detached_memberships)
    for table, detached in plan.detached_import_history:
        rows[table] = tuple(r for r in rows[table] if r not in detached)
    return schema, tuple((name, rows[name]) for name, _ in tables)


@editor_storage.scoped_write("import")
def execute_record_deletion(database_path, backup_directory, preview, *,
                            confirmed=False, development_mode=False, storage_context=None):
    if confirmed is not True or development_mode is not True:
        raise PermissionError("Record removal requires explicit confirmation and development mode.")
    if not isinstance(preview, RecordDeletionPreview):
        raise TypeError("An explicit record removal preview is required.")
    if not preview.eligible_for_further_review:
        raise ValueError("Record removal has unresolved blockers.")
    if preview.application_policy:
        from .application_title_storage import ApplicationTitleStorage
        if type(storage_context) is not ApplicationTitleStorage:
            raise PermissionError("Relationship-aware removal requires application-owned storage")
    _checked_scoped_target(storage_context, database_path, backup_directory)
    path = Path(database_path).expanduser().resolve(strict=True)
    if str(path) != preview.database_path or not path.is_file():
        raise ValueError("Record removal preview belongs to a different library.")
    directory = Path(backup_directory).expanduser().resolve()
    if directory == path:
        raise ValueError("Backup directory must not be the library file.")
    _checked_scoped_target(storage_context, path, directory)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=10)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        try:
            db.execute("BEGIN IMMEDIATE")
            current = _preview(db, path, preview.game_id, preview.version_id,
                               preview.replacement_preferred_version_id, preview.application_policy, preview.archive_policy)
            if current != preview or not current.eligible_for_further_review:
                raise ValueError("Library changed since removal review; preview again.")
            before = _snapshot(db)
            backup = _make_backup(path, directory, current.state_token, operation="deletion",
                                  **({} if storage_context is None else {"storage_context": storage_context}))
            editor_storage.create_extension(db)
            setup = _snapshot(db)
            _verify_extension_creation(before, setup)
            projected = _projection(setup, current)
            ids = (current.game_id,)
            kept = {r[0] for r in current.remaining_versions}
            removed = tuple(r[0] for r in current.original_versions if r[0] not in kept)
            artwork_history = (storage_context.retained_artwork_evidence(removed)
                               if current.archive_policy else {})
            acquisition_history = (storage_context.retained_acquisition_evidence(removed,db)
                                   if current.archive_policy else {})
            cancelled_artwork = (storage_context.cancel_pending_artwork_for_removal(removed)
                                 if current.archive_policy else {})
            meta = {"game_id": current.game_id, "version_id": current.version_id,
                    "replacement_preferred_version_id": current.replacement_preferred_version_id,
                    "pre_deletion_state_token": current.state_token, "backup_filename": backup.name}
            if current.application_policy:
                meta["application_policy"] = True
            if current.archive_policy:
                meta["archive_policy"] = True
            if artwork_history:
                meta["retained_artwork_history"] = artwork_history
            if acquisition_history:
                meta["retained_acquisition_history"] = acquisition_history
            if cancelled_artwork:
                meta["cancelled_artwork_jobs"] = cancelled_artwork
            if current.detached_import_history:
                meta["detached_import_history_sha256"] = _import_history_digest(current.detached_import_history)
            audit = (uuid4().hex, "delete_library_records", _json(ids),
                     _json({**meta, **_selected_rows(before, ids)}),
                     _json({**meta, **_selected_rows(projected, ids)}),
                     datetime.now(timezone.utc).isoformat())
            expected = _with_audit(projected, audit)
            # Remove child records before the parent; exact inverse restores parent first.
            for table, detached in sorted(current.detached_import_history,key=lambda item:item[0]=="digital_records"):
                for row in detached:
                    predicate, args = _history_key(table, row)
                    if db.execute(f'DELETE FROM "{table}" WHERE {predicate}', args).rowcount != 1:
                        raise RuntimeError("Reviewed imported catalog evidence changed.")
            for vid in removed:
                if db.execute("DELETE FROM game_versions WHERE id=? AND game_id=?",
                              (vid, current.game_id)).rowcount != 1:
                    raise RuntimeError("Reviewed version row changed.")
            if current.version_id is None:
                for cid, gid in current.detached_memberships:
                    if db.execute("DELETE FROM gam_user_collection_members WHERE collection_id=? AND game_id=?", (cid,gid)).rowcount != 1:
                        raise RuntimeError("Reviewed collection membership changed.")
                if db.execute("DELETE FROM games WHERE id=?", ids).rowcount != 1:
                    raise RuntimeError("Reviewed game row changed.")
            elif current.replacement_preferred_version_id is not None:
                if db.execute("UPDATE game_versions SET is_preferred=1 WHERE id=? AND game_id=?",
                              (current.replacement_preferred_version_id, current.game_id)).rowcount != 1:
                    raise RuntimeError("Reviewed replacement preference changed.")
            _record_audit(db, audit)
            if _snapshot(db) != expected:
                raise RuntimeError("Removal would change records outside the reviewed operation.")
            _check(db)
            if storage_context is not None:
                _checked_scoped_target(storage_context, path, directory)
                storage_context.checked_operation_backup(backup)
            if current.archive_policy:
                storage_context.validate_projection(db, backup, archive_detach_ids=removed, artwork_history=artwork_history,
                                                    cancelled_artwork=cancelled_artwork,acquisition_history=acquisition_history)
            else:
                editor_storage.validate_application_projection(storage_context, db, backup)
            db.commit()
            return RecordDeletionResult(current.game_id, removed, current.version_id is None,
                                        str(backup), audit[0])
        except BaseException:
            db.rollback()
            raise

