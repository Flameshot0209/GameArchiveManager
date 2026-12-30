"""Confirmed development-only transfer of an existing saved console version.

No save-back or production activation. The same preflight is recomputed under
a writer reservation and bound to the exact reviewed database state. The initial
subset deliberately refuses incomplete package binding/alias/decision
dependencies and validates original spreadsheet provenance separately. Both logical games and the version ID survive; attachments and
historical records are preserved byte-for-byte at the SQLite row level.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

from . import editor_storage
from .moving_alias_transfer import verify_moved_aliases
from .global_alias_transfer import verify_narrowed_aliases
from .deferred_transfer_evidence import affected_deferrals
from .import_provenance import affected_imports
from .alias_transfer_evidence import retained_scoped_aliases
from .package_transfer_evidence import affected_bound_packages
from .pre_import_backup import PreImportBackup
from .version_transfer_preview import (
    VersionTransferPreview,
    _preview_in_transaction,
    _snapshot,
    _state_token,
)


@dataclass(frozen=True)
class VersionTransferResult:
    version_id: str
    source_game_id: str
    destination_game_id: str
    source_preferred_version_id: str
    destination_preferred_version_id: str
    backup_path: str
    audit_id: str


def _checked_scoped_target(storage_context, database_path, backup_directory):
    if storage_context is not None:
        from .generated_title_storage import GeneratedTitleStorage
        from .application_title_storage import ApplicationTitleStorage
        if type(storage_context) not in (GeneratedTitleStorage, ApplicationTitleStorage):
            raise ValueError("Exact generated or application title storage required.")
        return storage_context.checked_advanced_target(database_path, backup_directory)


def _make_scoped_backup(path, directory, state_token, operation, context):
    _checked_scoped_target(context, path, directory)
    staged = context.create_operation_backup(operation)
    try:
        context.checked_stage(staged)
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as source:
            source.execute("PRAGMA query_only=ON")
            context.checked_stage(staged)
            with closing(sqlite3.connect(staged.as_uri() + "?mode=rw", uri=True, timeout=10)) as destination:
                source.backup(destination)
        context.checked_stage(staged)
        with staged.open("rb+") as stream:
            info = os.fstat(stream.fileno())
            current = context.checked_stage(staged).stat()
            if (info.st_dev, info.st_ino) != (current.st_dev, current.st_ino) or info.st_nlink != 1:
                raise ValueError("Scoped operation backup changed before flushing.")
            stream.flush()
            os.fsync(stream.fileno())
        digest = context.operation_stage_fingerprint(staged)
        context.checked_stage(staged)
        PreImportBackup._validate(staged)
        context.checked_stage(staged)
        with closing(sqlite3.connect(staged.as_uri() + "?mode=ro", uri=True, timeout=10)) as copied:
            copied.execute("PRAGMA query_only=ON")
            copied.execute("BEGIN")
            if _state_token(copied) != state_token:
                raise RuntimeError("Editor backup does not match the reviewed library state.")
        return context.finalize_operation_backup(staged, digest)
    finally:
        context.discard_stage(staged)


def _make_backup(path: Path, directory: Path, state_token: str, *, operation: str = "transfer",
                 storage_context=None) -> Path:
    """Publish a unique validated snapshot of the exact pre-write library."""
    if operation not in {"transfer", "merge", "recovery", "deletion", "manual"}:
        raise ValueError("Unknown editor backup operation.")
    if storage_context is not None:
        return _make_scoped_backup(path, directory, state_token, operation, storage_context)
    directory.mkdir(parents=True, exist_ok=True)
    identifier = uuid4().hex
    staged = directory / f".pre_{operation}_{identifier}.pending"
    final = directory / f"master_library.pre_{operation}.{identifier}.sqlite3"
    if final.exists():
        raise FileExistsError("Editor backup destination already exists.")
    # Exclusive creation prevents replacing an unrelated staging file.
    with staged.open("xb"):
        pass
    try:
        with closing(sqlite3.connect(
            path.as_uri() + "?mode=ro", uri=True, timeout=10
        )) as source, closing(sqlite3.connect(staged)) as destination:
            source.execute("PRAGMA query_only=ON")
            source.backup(destination)
        PreImportBackup._validate(staged)
        with closing(sqlite3.connect(
            staged.as_uri() + "?mode=ro", uri=True, timeout=10
        )) as copied:
            copied.execute("PRAGMA query_only=ON")
            copied.execute("BEGIN")
            if _state_token(copied) != state_token:
                raise RuntimeError("Editor backup does not match the reviewed library state.")
        with staged.open("rb+") as stream:
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, final)
        return final
    finally:
        staged.unlink(missing_ok=True)


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _audit_row(preview: VersionTransferPreview) -> tuple:
    moving = preview.version
    source_preferred = next(v.version_id for v in preview.source.versions if v.preferred)
    target_preferred = next(v.version_id for v in preview.destination.versions if v.preferred)
    common = {
        "version_id": moving.version_id,
        "platform": moving.platform,
        "edition": moving.edition,
    }
    return (
        uuid4().hex,
        "transfer_version",
        _json((preview.source.game_id, preview.destination.game_id)),
        _json({**common, "owner_game_id": preview.source.game_id,
               "source_preferred": source_preferred,
               "destination_preferred": target_preferred}),
        _json({**common, "owner_game_id": preview.destination.game_id,
               "source_preferred": preview.source_preferred_after,
               "destination_preferred": preview.destination_preferred_after}),
        datetime.now(timezone.utc).isoformat(),
    )


def _record_audit(db: sqlite3.Connection, row: tuple) -> None:
    db.execute("INSERT INTO gam_editor_audit VALUES (?,?,?,?,?,?)", row)


def _verify_extension_creation(before: tuple, after: tuple) -> None:
    """The only permitted new schema is the existing reviewed editor extension."""
    before_schema, before_tables = before
    after_schema, after_tables = after
    original = dict(before_tables)
    current = dict(after_tables)
    if any(current.get(name) != rows for name, rows in original.items()):
        raise RuntimeError("Editor setup changed existing library records.")
    if not set(before_schema) <= set(after_schema):
        raise RuntimeError("Editor setup altered existing library schema.")
    additions = set(current) - set(original)
    if not additions <= set(editor_storage.TABLE_SQL):
        raise RuntimeError("Unexpected editor schema extension.")
    # Schema changes should be exactly the extension's declared tables and
    # their automatic indexes, not extra views, triggers or unrelated tables.
    for kind, name, table, _ in set(after_schema) - set(before_schema):
        if table not in additions or kind not in {"table", "index"}:
            raise RuntimeError("Unexpected editor schema object.")


def _expected_after(before: tuple, preview: VersionTransferPreview, audit: tuple, alias_audit=None) -> tuple:
    schema, tables = before
    expected = dict(tables)
    versions = []
    for vid, gid, platform, edition, preferred in expected["game_versions"]:
        if vid == preview.version.version_id:
            gid = preview.destination.game_id
            preferred = 0
        elif preview.version.preferred and vid == preview.source_preferred_after:
            preferred = 1
        versions.append((vid, gid, platform, edition, preferred))
    expected["game_versions"] = tuple(sorted(versions, key=repr))
    if preview.alias_moves or preview.narrowed_aliases:
        by_id = {m.alias_id: m for m in (*preview.alias_moves, *preview.narrowed_aliases)}
        expected["game_title_aliases"] = tuple(sorted(
            (by_id[row[0]].row(after=True) if row[0] in by_id else row
             for row in expected["game_title_aliases"]), key=repr))
    expected["gam_editor_audit"] = tuple(sorted(
        (*expected["gam_editor_audit"], audit, *((alias_audit,) if alias_audit else ())), key=repr
    ))
    return schema, tuple((name, expected[name]) for name, _ in tables)


@editor_storage.scoped_write("import")
def execute_version_transfer(
    database_path: str | Path,
    backup_directory: str | Path,
    preview: VersionTransferPreview,
    *,
    confirmed: bool = False,
    development_mode: bool = False,
    storage_context=None,
) -> VersionTransferResult:
    """Transfer only a freshly reviewed, unblocked existing version.

    Development opt-in does not grant production authorization. Callers must
    use an explicitly approved disposable development target. The GUI exposes
    this writer only in the temporary sandbox; no save-back or actual file operations exist.
    """
    if development_mode is not True or confirmed is not True:
        raise PermissionError("Transfer requires explicit development mode and confirmation.")
    if not isinstance(preview, VersionTransferPreview):
        raise TypeError("An explicit version-transfer preview is required.")
    if not preview.eligible_for_further_review:
        raise ValueError("Transfer has unresolved preflight blockers.")
    _checked_scoped_target(storage_context, database_path, backup_directory)
    path = Path(database_path).expanduser().resolve(strict=True)
    if str(path) != preview.database_path or not path.is_file():
        raise ValueError("Transfer preview belongs to a different library.")
    directory = Path(backup_directory).expanduser().resolve()
    if directory == path:
        raise ValueError("Backup directory must not be the library file.")

    _checked_scoped_target(storage_context, path, directory)
    with closing(sqlite3.connect(
        path.as_uri() + "?mode=rw", uri=True, timeout=10
    )) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=10000")
        try:
            db.execute("BEGIN IMMEDIATE")
            current = _preview_in_transaction(
                db, path, preview.source.game_id, preview.destination.game_id,
                preview.version.version_id,
                replacement_preferred_version_id=preview.replacement_preferred_version_id,
                reassign_moving_aliases=preview.reassign_moving_aliases,
                narrow_destination_aliases=preview.narrow_destination_aliases,
                narrow_source_aliases=preview.narrow_source_aliases,
            )
            if current != preview or not current.eligible_for_further_review:
                raise ValueError("Library changed since transfer review; preview again.")
            before = _snapshot(db)
            backup = _make_backup(path, directory, current.state_token,
                                  **({} if storage_context is None else {"storage_context": storage_context}))

            editor_storage.create_extension(db)
            setup = _snapshot(db)
            _verify_extension_creation(before, setup)
            audit = _audit_row(current)
            alias_audit = None
            if current.narrowed_aliases and (current.alias_moves or current.narrow_source_aliases):
                changes = (*current.alias_moves, *current.narrowed_aliases)
                alias_audit = (uuid4().hex, 'reconcile_transfer_aliases', audit[2],
                               _json({'transfer_audit_id': audit[0], 'rows': [n.row() for n in changes]}),
                               _json({'transfer_audit_id': audit[0], 'rows': [n.row(after=True) for n in changes]}),
                               datetime.now(timezone.utc).isoformat())
            elif current.alias_moves:
                alias_audit = (uuid4().hex, 'reassign_version_aliases', audit[2],
                               _json({'transfer_audit_id': audit[0], 'rows': [m.row() for m in current.alias_moves]}),
                               _json({'transfer_audit_id': audit[0], 'rows': [m.row(after=True) for m in current.alias_moves]}),
                               datetime.now(timezone.utc).isoformat())
            elif current.narrowed_aliases:
                alias_audit = (uuid4().hex, 'narrow_destination_aliases', audit[2],
                               _json({'transfer_audit_id': audit[0], 'rows': [n.row() for n in current.narrowed_aliases]}),
                               _json({'transfer_audit_id': audit[0], 'rows': [n.row(after=True) for n in current.narrowed_aliases]}),
                               datetime.now(timezone.utc).isoformat())
            expected = _expected_after(setup, current, audit, alias_audit)

            moved = db.execute(
                "UPDATE game_versions SET game_id=?,is_preferred=0 WHERE id=? AND game_id=?",
                (current.destination.game_id, current.version.version_id, current.source.game_id),
            ).rowcount
            if moved != 1:
                raise RuntimeError("Existing version ownership changed during transfer.")
            if current.version.preferred:
                replaced = db.execute(
                    "UPDATE game_versions SET is_preferred=1 WHERE id=? AND game_id=?",
                    (current.source_preferred_after, current.source.game_id),
                ).rowcount
                if replaced != 1:
                    raise RuntimeError("Replacement preferred version is no longer valid.")
            _record_audit(db, audit)
            if alias_audit:
                for move in current.alias_moves:
                    if db.execute('UPDATE game_title_aliases SET game_id=? WHERE id=? AND game_id=?',
                                  (move.destination_game_id, move.alias_id, move.source_game_id)).rowcount != 1:
                        raise RuntimeError('Reviewed alias ownership changed.')
                for change in current.narrowed_aliases:
                    if db.execute("UPDATE game_title_aliases SET platform=? WHERE id=? AND game_id=? AND platform=''",
                                  (change.scope, change.alias_id, change.owner)).rowcount != 1:
                        raise RuntimeError('Reviewed global alias scope changed.')
                _record_audit(db, alias_audit)
            verify_narrowed_aliases(db, current.narrowed_aliases)
            verify_moved_aliases(db, current.alias_moves)
            if _snapshot(db) != expected:
                raise RuntimeError("Transfer would change records outside the reviewed operation.")
            if not editor_storage.validate_extension(db):
                raise RuntimeError("Transfer audit extension is missing.")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("Transfer would break library relationships.")
            # Validate the new audit against every affected historical import
            # after updating ownership, but before committing. Original source
            # rows are protected by the exact snapshot comparison above.
            affected_imports(db, current.source.game_id, current.destination.game_id,
                             current.version.version_id)
            if affected_bound_packages(db, current.source.game_id, current.destination.game_id,
                                       current.version.version_id) != current.package_history:
                raise RuntimeError("Package membership evidence changed during transfer.")
            if retained_scoped_aliases(db, current.source.game_id, current.destination.game_id,
                                       current.version.platform,
                                       excluded=(tuple((m.destination_game_id, m.title, m.scope)
                                                       for m in current.alias_moves)
                                                 + tuple((n.owner, n.title, n.scope) for n in current.narrowed_aliases))) != current.retained_aliases:
                raise RuntimeError("Retained scoped alias evidence changed during transfer.")
            if affected_deferrals(db, current.source.game_id, current.destination.game_id) != current.preserved_deferrals:
                raise RuntimeError("Saved Review Later evidence changed during transfer.")
            if storage_context is not None:
                _checked_scoped_target(storage_context, path, directory)
                storage_context.checked_operation_backup(backup)
            editor_storage.validate_application_projection(storage_context, db, backup)
            db.commit()
            return VersionTransferResult(
                current.version.version_id, current.source.game_id, current.destination.game_id,
                current.source_preferred_after, current.destination_preferred_after,
                str(backup), audit[0],
            )
        except BaseException:
            db.rollback()
            raise

