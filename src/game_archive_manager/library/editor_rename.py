"""Confirmed development-only title/alias and reconciliation decision writer.

No merges, version transfers, source edits or archive operations. Opening and
previewing are read-only. Writes require an explicit development opt-in and
confirmation; core schema v1 and all existing IDs remain unchanged.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import os
import sqlite3
from uuid import uuid4

from .pre_import_backup import PreImportBackup
from .title_identity import game_title_keys, logical_title
from .title_aliases import read_aliases, source_game_ids
from . import editor_storage as storage

PRE_EDIT_BACKUP_FILENAME = 'master_library.pre_edit.sqlite3'


def _norm(text: str) -> str:
    return ' '.join(text.casefold().split())


def _title(text: str) -> str:
    if not isinstance(text, str):
        raise ValueError('Title must be text')
    value = ' '.join(text.split())
    if not value or len(value) > 400 or '\x00' in value:
        raise ValueError('Title must be 1-400 nonempty characters without NUL')
    return value


def _platform(text: str) -> str:
    if not isinstance(text, str):
        raise ValueError('Console must be text')
    value = ' '.join(text.split())
    if len(value) > 80 or '\x00' in value:
        raise ValueError('Console must be at most 80 characters')
    return value


def _reason(text: str) -> str:
    if not isinstance(text, str) or len(text) > 2000 or '\x00' in text:
        raise ValueError('Reason must be text up to 2000 characters without NUL')
    return text.strip()


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False)


@dataclass(frozen=True)
class RenamePreview:
    game_id: str
    old_title: str
    new_title: str
    version_count: int
    change_needed: bool
    previous_title_will_be_alias: bool
    state_token: str


@dataclass(frozen=True)
class AliasPreview:
    game_id: str
    source_title: str
    platform: str
    change_needed: bool
    state_token: str
    current_title: str


@dataclass(frozen=True)
class DecisionPreview:
    action: str
    game_ids: tuple[str, ...]
    kind: str
    evidence_signature: str
    reason: str
    change_needed: bool
    state_token: str
    evidence_json: str = ''


@dataclass(frozen=True)
class EditorResult:
    changed: bool
    game_id: str
    current_title: str
    backup_path: str | None


@dataclass(frozen=True)
class DecisionResult:
    changed: bool
    game_ids: tuple[str, ...]
    backup_path: str | None
    decision_id: str | None = None


class LibraryTitleEditor:
    """Explicit-only edits, gated off by default pending production review."""

    def __init__(self, database_path: str | Path, backup_directory: str | Path,
                 *, development_mode: bool = False, storage_context=None):
        if type(development_mode) is not bool:
            raise ValueError('development_mode must be a boolean')
        self.development_mode = development_mode
        self._storage_context = storage_context
        if storage_context is not None:
            from .generated_library_placement import GeneratedLibraryPlacement
            from .generated_title_storage import GeneratedTitleStorage
            from .application_title_storage import ApplicationTitleStorage
            if not ((type(storage_context) is GeneratedLibraryPlacement and development_mode is False)
                    or (type(storage_context) in (GeneratedTitleStorage, ApplicationTitleStorage)
                        and development_mode is True)):
                raise ValueError("Exact generated read-only library or basic editor sandbox required.")
        self.database_path = Path(database_path).expanduser().resolve()
        self.backup_directory = Path(backup_directory).expanduser().resolve()
        self.backup_path = self.backup_directory / PRE_EDIT_BACKUP_FILENAME
        if self.database_path == self.backup_path:
            raise ValueError('Backup path cannot be the live library')
        self.checked_database()

    def checked_database(self, *, writable=False):
        context = self._storage_context
        if context is not None:
            if self.development_mode:
                return context.checked_target(self.database_path, self.backup_directory)
            if writable:
                raise PermissionError("Generated original library is read-only.")
            return context.require_library(self.database_path)
        return self.database_path

    def _connect(self, *, writable: bool = False) -> sqlite3.Connection:
        target = self.checked_database(writable=writable)
        if not target.is_file():
            raise FileNotFoundError('Master Library database does not exist')
        db = sqlite3.connect(target.as_uri() + '?mode=' + ('rw' if writable else 'ro'),
                             uri=True, timeout=10)
        db.execute('PRAGMA foreign_keys=ON')
        try:
            self._check_schema(db)
            self.checked_database(writable=writable)
        except BaseException:
            db.close()
            raise
        return db

    @staticmethod
    def _check_schema(db: sqlite3.Connection) -> None:
        if db.execute('PRAGMA user_version').fetchone()[0] != 1:
            raise ValueError('Master Library schema v1 required')
        for name, fields in {'games': {'id', 'title'},
                             'game_versions': {'id', 'game_id', 'platform'}}.items():
            got = {row[1] for row in db.execute(f'PRAGMA table_info("{name}")')}
            if not fields.issubset(got):
                raise ValueError(f'Master Library missing required table {name}')
        read_aliases(db)  # validates existing legacy alias schema; never creates it
        storage.validate_extension(db)
        if db.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('Library has broken foreign keys')

    @staticmethod
    def _game(db, game_id: str):
        if not isinstance(game_id, str) or not game_id.strip():
            raise ValueError('Choose one game ID')
        found = db.execute('SELECT id,title FROM games WHERE id=?', (game_id,)).fetchone()
        if found is None:
            raise ValueError('Selected logical game does not exist')
        return found

    @staticmethod
    def _platforms(db, game_id: str) -> tuple[str, ...]:
        return tuple(row[0] for row in db.execute(
            'SELECT platform FROM game_versions WHERE game_id=? ORDER BY id', (game_id,)))

    @staticmethod
    def _state_token(db) -> str:
        names = {'games', 'game_versions', 'game_title_aliases', 'archive_packages',
                 'archive_package_members', 'spreadsheet_import_rows',
                 'gam_package_source_bindings', 'gam_package_binding_metadata', *storage.TABLE_SQL}
        evidence = []
        for name, sql in db.execute("SELECT name,sql FROM sqlite_master WHERE type='table' ORDER BY name"):
            if name in names:
                rows = db.execute(f'SELECT * FROM "{name}"').fetchall()
                evidence.append((name, sql, sorted(rows, key=lambda row: _json(row))))
        return sha256(_json(evidence).encode('utf-8')).hexdigest()

    @staticmethod
    def _alias_table(db):
        db.execute('''CREATE TABLE IF NOT EXISTS game_title_aliases (
            id TEXT PRIMARY KEY,
            game_id TEXT NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
            source_title TEXT NOT NULL COLLATE NOCASE,
            platform TEXT NOT NULL DEFAULT '' COLLATE NOCASE,
            created_at TEXT NOT NULL,
            UNIQUE(source_title,platform)
        )''')
        db.execute('CREATE INDEX IF NOT EXISTS idx_title_alias_game ON game_title_aliases(game_id)')

    @classmethod
    def _assert_unambiguous(cls, db, game_id: str, title: str, platform: str = '', *, for_alias=False):
        # Read the same complete console evidence in one ordered query. A
        # per-game lookup scans game_versions repeatedly on large libraries.
        platforms_by_game = {}
        for owner, console in db.execute(
                'SELECT game_id,platform FROM game_versions ORDER BY game_id,id'):
            platforms_by_game.setdefault(owner, []).append(console)
        own_platforms = (platform,) if platform else platforms_by_game.get(game_id, ())
        # A trusted qualifier may be redundant, but cannot be the entire name.
        # Explicit alias scope is its source-console context; otherwise only
        # the selected game's actual versions supply trusted console evidence.
        if any(not logical_title(title, console).strip() for console in own_platforms):
            raise ValueError('Title must include a logical game name beyond its console qualifier')
        keys = game_title_keys(title, own_platforms)
        separate = set(storage.separate_pairs(db))
        for found_id, name in db.execute('SELECT id,title FROM games'):
            if found_id == game_id:
                continue
            found_platforms = platforms_by_game.get(found_id, ())
            if keys & game_title_keys(name, found_platforms):
                # A scoped alias cannot identify another console's unrelated game.
                if platform and not any(_norm(p) == _norm(platform)
                                        for p in found_platforms):
                    continue
                if not for_alias and tuple(sorted((game_id, found_id))) in separate:
                    continue
                raise ValueError('Title already belongs to a different game; review or keep games separate')
        for owner, existing, scope in read_aliases(db):
            if owner == game_id or (scope and platform and _norm(scope) != _norm(platform)):
                continue
            existing_platforms = (scope,) if scope else platforms_by_game.get(owner, ())
            if keys & game_title_keys(existing, existing_platforms):
                raise ValueError('Title alias is already assigned to another game')

    @classmethod
    def _rename_requires_alias(cls, db, game_id: str) -> bool:
        from .package_source_bindings import package_member_rename_requires_alias
        return package_member_rename_requires_alias(db, game_id)

    def games(self) -> tuple[tuple[str, str, int], ...]:
        with closing(self._connect()) as db:
            db.execute('BEGIN')
            return tuple(db.execute('''SELECT g.id,g.title,COUNT(v.id)
                FROM games g LEFT JOIN game_versions v ON v.game_id=g.id
                GROUP BY g.id,g.title ORDER BY g.title COLLATE NOCASE,g.id'''))

    def aliases(self, game_id: str) -> tuple[tuple[str, str], ...]:
        with closing(self._connect()) as db:
            db.execute('BEGIN')
            self._game(db, game_id)
            return tuple(sorted(((name, scope) for gid, name, scope in read_aliases(db) if gid == game_id),
                                key=lambda pair: (_norm(pair[0]), pair[1])))

    def separate_pairs(self) -> tuple[tuple[str, str], ...]:
        with closing(self._connect()) as db:
            db.execute('BEGIN')
            return storage.separate_pairs(db)

    def deferred(self) -> tuple[storage.DeferredDecision, ...]:
        with closing(self._connect()) as db:
            db.execute('BEGIN')
            return storage.deferred(db)

    def recommendation_context(self):
        """One consistent read transaction, without creating extension tables."""
        with closing(self._connect()) as db:
            db.execute('BEGIN')
            columns = {row[1] for row in db.execute('PRAGMA table_info(game_versions)')}
            edition = 'edition' if 'edition' in columns else "''"
            snapshot = tuple({'id': gid, 'title': title, 'versions': tuple(
                {'id': vid, 'platform': platform, 'edition': value}
                for vid, platform, value in db.execute(
                    f'SELECT id,platform,{edition} FROM game_versions WHERE game_id=? ORDER BY id', (gid,)))}
                for gid, title in db.execute('SELECT id,title FROM games ORDER BY id'))
            aliases = {}
            for gid, name, scope in read_aliases(db):
                aliases.setdefault(gid, []).append((name, scope))
            return (snapshot, {gid: tuple(items) for gid, items in aliases.items()},
                    storage.separate_pairs(db), storage.deferred(db))

    def preview_rename(self, game_id: str, new_title: str,
                       *, remember_old_title: bool = True) -> RenamePreview:
        new = _title(new_title)
        if type(remember_old_title) is not bool:
            raise ValueError('remember_old_title must be a boolean')
        with closing(self._connect()) as db:
            db.execute('BEGIN')
            _, old = self._game(db, game_id)
            changed = new != old
            if changed:
                self._assert_unambiguous(db, game_id, new)
                if remember_old_title:
                    self._assert_unambiguous(db, game_id, old, for_alias=True)
                elif self._rename_requires_alias(db, game_id):
                    raise ValueError('Legacy package member needs its previous-title alias until source bindings are reviewed')
            count = db.execute('SELECT COUNT(*) FROM game_versions WHERE game_id=?', (game_id,)).fetchone()[0]
            return RenamePreview(game_id, old, new, count, changed, changed and remember_old_title,
                                 self._state_token(db))

    def preview_alias(self, game_id: str, source_title: str, *, platform: str = '') -> AliasPreview:
        title, scope = _title(source_title), _platform(platform)
        with closing(self._connect()) as db:
            db.execute('BEGIN')
            _, canonical = self._game(db, game_id)
            changed = _norm(title) != _norm(canonical) and not any(
                gid == game_id and _norm(name) == _norm(title) and _norm(old_scope) == _norm(scope)
                for gid, name, old_scope in read_aliases(db))
            if changed:
                self._assert_unambiguous(db, game_id, title, scope, for_alias=True)
            return AliasPreview(game_id, title, scope, changed, self._state_token(db), canonical)

    @staticmethod
    def _subject_ids(db, game_ids) -> tuple[str, ...]:
        if isinstance(game_ids, (str, bytes)):
            raise ValueError('Choose explicit stable game IDs')
        ids = tuple(game_ids)
        if not ids or len(ids) > 100 or any(not isinstance(gid, str) or not gid.strip() for gid in ids):
            raise ValueError('Choose 1-100 valid stable game IDs')
        if len(set(ids)) != len(ids):
            raise ValueError('Decision game IDs must be distinct')
        for gid in ids:
            LibraryTitleEditor._game(db, gid)
        return tuple(sorted(ids))

    def preview_keep_separate(self, left: str, right: str, *, reason: str = '') -> DecisionPreview:
        reason = _reason(reason)
        with closing(self._connect()) as db:
            db.execute('BEGIN')
            ids = self._subject_ids(db, (left, right))
            return DecisionPreview('keep_separate', ids, '', '', reason,
                                   ids not in storage.separate_pairs(db), self._state_token(db))

    def preview_review_later(self, game_ids, kind: str, evidence_signature: str,
                             *, reason: str = '') -> DecisionPreview:
        kind, signature, reason = _platform(kind), _title(evidence_signature), _reason(reason)
        if not kind:
            raise ValueError('Review Later needs a recommendation kind')
        with closing(self._connect()) as db:
            db.execute('BEGIN')
            ids = self._subject_ids(db, game_ids)
            changed = not any(record.game_ids == ids and record.kind == kind and
                              record.evidence_signature == signature for record in storage.deferred(db))
            version_columns = {row[1] for row in db.execute('PRAGMA table_info(game_versions)')}
            edition = 'edition' if 'edition' in version_columns else "''"
            games = []
            for gid in ids:
                games.append({'id': gid, 'title': self._game(db, gid)[1], 'versions': [
                    {'id': vid, 'platform': platform, 'edition': value} for vid, platform, value in db.execute(
                        f'SELECT id,platform,{edition} FROM game_versions WHERE game_id=? ORDER BY id', (gid,))]})
            evidence = {'game_ids': ids, 'games': games, 'kind': kind,
                        'evidence_signature': signature, 'aliases': [
                            {'game_id': gid, 'title': name, 'platform': scope}
                            for gid, name, scope in read_aliases(db) if gid in ids]}
            return DecisionPreview('review_later', ids, kind, signature, reason, changed,
                                   self._state_token(db), _json(evidence))

    def _make_backup(self):
        # The caller already holds BEGIN IMMEDIATE; no edits have happened yet.
        base = PreImportBackup._validate(self.checked_database(writable=True))
        context = self._storage_context
        if context is None:
            self.backup_directory.mkdir(parents=True, exist_ok=True)
            stage = self.backup_directory / f'.editor_{uuid4().hex}.pending'
        else:
            stage = context.create_backup_stage(self.backup_path)
        try:
            with closing(self._connect()) as src:
                if context is not None:
                    context.checked_stage(stage)
                with closing(sqlite3.connect(stage)) as dest:
                    src.backup(dest)
            if context is not None:
                context.checked_stage(stage)
            if PreImportBackup._validate(stage) != base:
                raise RuntimeError('Library changed while staging backup; retry')
            if context is not None:
                context.checked_stage(stage)
            with closing(self._connect()) as source, closing(sqlite3.connect(stage)) as copied:
                if self._state_token(source) != self._state_token(copied):
                    raise RuntimeError('Backup does not match the confirmed library state')
            if context is not None:
                context.checked_stage(stage)
            with stage.open('rb+') as handle:
                handle.flush()
                os.fsync(handle.fileno())
            if context is None:
                os.replace(stage, self.backup_path)
            else:
                context.publish_backup(stage, self.backup_path)
            return str(self.backup_path)
        finally:
            if context is None:
                stage.unlink(missing_ok=True)
            else:
                context.discard_stage(stage)

    def _write(self, plan, *, confirmed, expected_state, operation, game_ids, before, after, callback):
        from .application_title_storage import ApplicationTitleStorage
        context = self._storage_context
        if (type(context) is ApplicationTitleStorage and operation == "rename" and plan.change_needed):
            if confirmed is not True or self.development_mode is not True:
                raise PermissionError("Explicit application title confirmation required")
            with context.advanced_admission(allow_active=True):
                linked = context.basic_rename_evidence(
                    game_ids, remember_old_title=after.get("remember_old_title"))
                if linked:
                    after = {**after, "linked_artwork": linked}
                return self._write_held(plan, confirmed=confirmed, expected_state=expected_state,
                                        operation=operation, game_ids=game_ids, before=before, after=after,
                                        callback=callback)
        with storage.scoped_title_admission(self._storage_context, "import",
                development_mode=self.development_mode, confirmed=confirmed):
            return self._write_held(plan, confirmed=confirmed, expected_state=expected_state,
                                    operation=operation, game_ids=game_ids, before=before, after=after,
                                    callback=callback)

    def _write_held(self, plan, *, confirmed, expected_state, operation, game_ids, before, after, callback):
        if confirmed is not True:
            raise PermissionError('Editing requires explicit confirmation')
        if not self.development_mode:
            raise PermissionError('Editor writes require explicit development_mode=True; production use is not approved')
        if expected_state is not None and (not isinstance(expected_state, str) or expected_state != plan.state_token):
            raise ValueError('Library changed since confirmation; preview again')
        with closing(self._connect(writable=True)) as db:
            try:
                db.execute('BEGIN IMMEDIATE')
                self._check_schema(db)
                if self._state_token(db) != plan.state_token:
                    raise ValueError('Library changed after preview; retry')
                if not plan.change_needed:
                    db.rollback()
                    return None, None
                backup = self._make_backup()
                storage.create_extension(db)
                time = datetime.now(timezone.utc).isoformat()
                identifier = callback(db, time)
                db.execute('INSERT INTO gam_editor_audit VALUES (?,?,?,?,?,?)',
                           (uuid4().hex, operation, _json(game_ids), _json(before), _json(after), time))
                if db.execute('PRAGMA foreign_key_check').fetchone():
                    raise RuntimeError('Broken foreign keys during edit')
                self.checked_database(writable=True)
                db.commit()
                return backup, identifier
            except BaseException:
                db.rollback()
                raise

    def rename_game(self, game_id: str, new_title: str, *, confirmed: bool = False,
                    remember_old_title: bool = True, expected_old_title: str | None = None,
                    expected_state: str | None = None) -> EditorResult:
        if confirmed is not True:
            raise PermissionError('Renaming requires explicit confirmation')
        plan = self.preview_rename(game_id, new_title, remember_old_title=remember_old_title)
        if expected_old_title is not None and plan.old_title != expected_old_title:
            raise ValueError('Game title changed since confirmation')
        def edit(db, time):
            self._assert_unambiguous(db, game_id, plan.new_title)
            if remember_old_title:
                self._assert_unambiguous(db, game_id, plan.old_title, for_alias=True)
            elif self._rename_requires_alias(db, game_id):
                raise ValueError('Legacy package member needs its previous-title alias')
            self._alias_table(db)
            if remember_old_title and not any(gid == game_id and _norm(name) == _norm(plan.old_title) and not scope
                                             for gid, name, scope in read_aliases(db)):
                db.execute('INSERT INTO game_title_aliases VALUES (?,?,?,?,?)',
                           (uuid4().hex, game_id, plan.old_title, '', time))
            db.execute('UPDATE games SET title=? WHERE id=?', (plan.new_title, game_id))
        backup, _ = self._write(plan, confirmed=confirmed, expected_state=expected_state,
                               operation='rename', game_ids=(game_id,), before={'title': plan.old_title},
                               after={'title': plan.new_title, 'remember_old_title': remember_old_title}, callback=edit)
        return EditorResult(plan.change_needed, game_id, plan.new_title, backup)

    def add_source_alias(self, game_id: str, source_title: str, *, platform: str = '',
                         confirmed: bool = False, expected_state: str | None = None) -> EditorResult:
        if confirmed is not True:
            raise PermissionError('Adding a title alias requires explicit confirmation')
        plan = self.preview_alias(game_id, source_title, platform=platform)
        def edit(db, time):
            self._assert_unambiguous(db, game_id, plan.source_title, plan.platform, for_alias=True)
            self._alias_table(db)
            db.execute('INSERT INTO game_title_aliases VALUES (?,?,?,?,?)',
                       (uuid4().hex, game_id, plan.source_title, plan.platform, time))
        backup, _ = self._write(plan, confirmed=confirmed, expected_state=expected_state,
                               operation='add_alias', game_ids=(game_id,), before={},
                               after={'source_title': plan.source_title, 'platform': plan.platform}, callback=edit)
        return EditorResult(plan.change_needed, game_id, plan.current_title, backup)

    def keep_separate(self, left: str, right: str, *, reason: str = '', confirmed: bool = False,
                      expected_state: str | None = None) -> DecisionResult:
        plan = self.preview_keep_separate(left, right, reason=reason)
        def edit(db, time):
            db.execute('INSERT INTO gam_editor_separate VALUES (?,?,?,?)', (*plan.game_ids, plan.reason, time))
        backup, identifier = self._write(plan, confirmed=confirmed, expected_state=expected_state,
                                        operation=plan.action, game_ids=plan.game_ids, before={},
                                        after={'reason': plan.reason}, callback=edit)
        return DecisionResult(plan.change_needed, plan.game_ids, backup, identifier)

    def review_later(self, game_ids, kind: str, evidence_signature: str, *, reason: str = '',
                     confirmed: bool = False, expected_state: str | None = None) -> DecisionResult:
        plan = self.preview_review_later(game_ids, kind, evidence_signature, reason=reason)
        def edit(db, time):
            identifier = uuid4().hex
            db.execute('INSERT INTO gam_editor_deferred VALUES (?,?,?,?,?,?,?)',
                       (identifier, _json(plan.game_ids), plan.kind, plan.evidence_signature,
                        plan.evidence_json, plan.reason, time))
            db.executemany('INSERT INTO gam_editor_deferred_subjects VALUES (?,?)',
                           ((identifier, gid) for gid in plan.game_ids))
            return identifier
        backup, identifier = self._write(plan, confirmed=confirmed, expected_state=expected_state,
                                        operation=plan.action, game_ids=plan.game_ids, before={},
                                        after={'kind': plan.kind, 'evidence_signature': plan.evidence_signature,
                                               'reason': plan.reason}, callback=edit)
        return DecisionResult(plan.change_needed, plan.game_ids, backup, identifier)

    def match_source_title(self, title: str, platform: str = '') -> str | None:
        """Return only a unique canonical/alias owner; ambiguity never selects one."""
        title, platform = _title(title), _platform(platform)
        with closing(self._connect()) as db:
            db.execute('BEGIN')
            ids = source_game_ids(db, title, platform)
            return next(iter(ids)) if len(ids) == 1 else None

