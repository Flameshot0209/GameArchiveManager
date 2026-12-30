"""Optional package-membership extension for Master Library SQLite schema v1.

Keeps individual logical game/version rows independent of package/release groups.
Source-backed approval is all-or-nothing, after a validated pre-import backup.
No game files or source CSV are changed. No game is claimed app-hash-verified.

This independent service is not called by the existing spreadsheet importer/UI.
The GUI integration will be a separate tested milestone.
"""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import json
import sqlite3
from uuid import uuid4

from .package_intelligence import PackageReport, PackageProposal, analyze_csv
from .pre_import_backup import PreImportBackup
from .title_aliases import source_game_ids
from .title_identity import version_key
from .import_provenance import moved_import_keys
from .package_source_bindings import (matches_source_bindings, matches_legacy_alias_members,
                                     save_source_binding, validate_binding_schema)


@dataclass(frozen=True)
class PackageImportDraft:
    report: PackageReport
    source_sha256: str
    # Chosen source must stay byte-for-byte identical through approval/commit.


@dataclass(frozen=True)
class MemberPlan:
    package_name: str
    platform: str
    game_title: str
    source_row: int
    action: str  # create_game / add_version / use_version / manual_review
    game_id: str | None = None
    version_id: str | None = None
    reason: str = ''


@dataclass(frozen=True)
class PackageImportPreview:
    members: tuple[MemberPlan, ...]
    package_count: int
    conflicts: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return not self.conflicts and all(m.action != 'manual_review' for m in self.members)

    def totals(self) -> dict[str, int]:
        return {s: sum(m.action == s for m in self.members) for s in
                ('create_game', 'add_version', 'use_version', 'manual_review')}


@dataclass(frozen=True)
class PackageImportResult:
    created_packages: int
    created_games: int
    added_versions: int
    reused_versions: int
    linked_members: int
    already_imported: int
    backup_path: str | None


def prepare_package_draft(path: str | Path) -> PackageImportDraft:
    source = Path(path).expanduser().resolve(strict=True)
    report = analyze_csv(source)
    return PackageImportDraft(report, sha256(source.read_bytes()).hexdigest())


def _norm(s: str) -> str:
    return ' '.join(str(s).casefold().split())


def _check_core(db: sqlite3.Connection) -> None:
    if db.execute('PRAGMA user_version').fetchone()[0] != 1:
        raise RuntimeError('Expected Master Library schema version 1')
    for table, fields in {
        'games': {'id', 'title'},
        'game_versions': {'id', 'game_id', 'platform', 'edition', 'is_preferred'},
    }.items():
        have = {row[1] for row in db.execute(f'PRAGMA table_info("{table}")')}
        if not fields.issubset(have):
            raise RuntimeError('Missing required Master Library table: ' + table)
    if db.execute('PRAGMA foreign_key_check').fetchone():
        raise RuntimeError('Broken Master Library foreign keys')


def _proposal_conflicts(report: PackageReport) -> tuple[str, ...]:
    errors = list(report.conflicts)
    keys: set[tuple[str, str]] = set()
    for p in report.proposals:
        key = (_norm(p.name), _norm(p.platform))
        if not p.membership_auto_approvable or not p.name.strip() or not p.platform.strip() or not p.members:
            errors.append('Package needs explicit source correction: ' + p.name)
        if key in keys:
            errors.append('Duplicate package/group and console proposal: ' + p.name)
        keys.add(key)
        if len({_norm(m.game_title) for m in p.members}) != len(p.members):
            errors.append('Repeated game within one package: ' + p.name)
        for m in p.members:
            if not m.game_title.strip() or _norm(m.platform) != _norm(p.platform):
                errors.append('Missing title or console conflict: ' + p.name)
    return tuple(dict.fromkeys(errors))


def _resolve_member(db: sqlite3.Connection, package: PackageProposal, title: str, source_row: int) -> MemberPlan:
    if version_key(title, package.platform) in moved_import_keys(db):
        return MemberPlan(package.name, package.platform, title, source_row,
                          'manual_review', reason='Historical import evidence refers to a transferred version; review package membership')
    candidates = source_game_ids(db, title, package.platform)
    matches = [(gid, existing_title) for gid, existing_title in db.execute('SELECT id, title FROM games')
               if gid in candidates]
    if not matches:
        return MemberPlan(package.name, package.platform, title, source_row,
                          'create_game', reason='No exact-title logical game in the library')
    if len(matches) != 1:
        return MemberPlan(package.name, package.platform, title, source_row,
                          'manual_review', reason='More than one game matches this title')
    gid = matches[0][0]
    versions = [(vid, plat, edition) for vid, plat, edition in db.execute(
        'SELECT id,platform,edition FROM game_versions WHERE game_id=?', (gid,))
        if _norm(plat) == _norm(package.platform)]
    if len(versions) == 1 and not versions[0][2]:
        return MemberPlan(package.name, package.platform, title, source_row,
                          'use_version', game_id=gid, version_id=versions[0][0],
                          reason='Exact title and single matching console version')
    if versions:
        return MemberPlan(package.name, package.platform, title, source_row,
                          'manual_review', game_id=gid,
                          reason='Multiple or edition-specific console versions; explicit review required')
    return MemberPlan(package.name, package.platform, title, source_row,
                      'add_version', game_id=gid,
                      reason='Exact game title already exists on another console')


def _preview(db: sqlite3.Connection, draft: PackageImportDraft) -> PackageImportPreview:
    _check_core(db)
    conflicts = list(_proposal_conflicts(draft.report))
    matches = []
    # Also catch conflicts among as-yet-uncreated source children.
    # A title cannot appear as a newly created version on multiple consoles
    # without an explicit multi-console import strategy.
    new_titles: dict[str, set[str]] = {}
    for pkg in draft.report.proposals:
        for m in pkg.members:
            item = _resolve_member(db, pkg, m.game_title, m.source_row)
            matches.append(item)
            if item.action == 'create_game':
                new_titles.setdefault(_norm(m.game_title), set()).add(_norm(pkg.platform))
    for title, platforms in new_titles.items():
        if len(platforms) > 1:
            conflicts.append('New game occurs on different consoles in package proposals: ' + title)
    return PackageImportPreview(tuple(matches), len(draft.report.proposals), tuple(dict.fromkeys(conflicts)))


def preview_package_import(draft: PackageImportDraft, database_path: str | Path) -> PackageImportPreview:
    db_path = Path(database_path).expanduser().resolve(strict=True)
    with closing(sqlite3.connect(db_path.as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('PRAGMA foreign_keys=ON')
        return _preview(db, draft)


def _create_tables(db: sqlite3.Connection) -> None:
    # Additive extension; user_version remains 1 for compatibility with the
    # already-tested transactional import and LibraryGridAdapter.
    db.execute('''CREATE TABLE IF NOT EXISTS archive_packages (
        id TEXT PRIMARY KEY,
        package_name TEXT NOT NULL,
        platform TEXT NOT NULL,
        evidence TEXT NOT NULL CHECK(evidence IN
            ('explicit_column_c','repeated_column_i','singleton_column_i')),
        storage_relationship TEXT NOT NULL,
        source_sha256 TEXT NOT NULL,
        source_file TEXT NOT NULL,
        source_rows_json TEXT NOT NULL,
        UNIQUE (source_sha256,package_name,platform)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS archive_package_members (
        package_id TEXT NOT NULL REFERENCES archive_packages(id) ON DELETE RESTRICT,
        version_id TEXT NOT NULL REFERENCES game_versions(id) ON DELETE RESTRICT,
        source_row INTEGER NOT NULL,
        original_status TEXT NOT NULL,
        PRIMARY KEY(package_id,version_id)
    )''')
    db.execute('''CREATE INDEX IF NOT EXISTS idx_package_member_version
                  ON archive_package_members(version_id)''')


def _existing_schema_is_ours(db: sqlite3.Connection) -> bool:
    """Reject a foreign table with the same name before inserting."""
    expected = {
        'archive_packages': {'id','package_name','platform','evidence','storage_relationship',
                             'source_sha256','source_file','source_rows_json'},
        'archive_package_members': {'package_id','version_id','source_row','original_status'},
    }
    for table, required in expected.items():
        cols = {x[1] for x in db.execute(f'PRAGMA table_info("{table}")')}
        if cols and not required.issubset(cols):
            return False
    return True


def _verify_source(draft: PackageImportDraft) -> Path:
    p = Path(draft.report.source).expanduser().resolve(strict=True)
    if sha256(p.read_bytes()).hexdigest() != draft.source_sha256:
        raise ValueError('Source spreadsheet changed since preview; rescan it')
    # Do not trust a forged/mutated analysis object.
    fresh = analyze_csv(p)
    if (fresh.proposals != draft.report.proposals or fresh.source_rows != draft.report.source_rows
            or fresh.conflicts != draft.report.conflicts
            or fresh.standalone_releases != draft.report.standalone_releases):
        raise ValueError('Package analysis changed since preview; rescan it')
    return p


def apply_approved_packages(draft: PackageImportDraft, database_path: str | Path,
                            backup_directory: str | Path, *, confirmed: bool = False,
                            create_missing_games: bool = False,
                            development_mode: bool = False) -> PackageImportResult:
    """One explicitly confirmed transaction, with integrity-checked backup.

    Only exact title+console identity is reused. Missing games/versions may
    be created only when separately authorized by create_missing_games=True.
    This is an independent API, not yet invoked by the main import window.
    """
    if confirmed is not True:
        raise PermissionError('Final package membership import requires explicit confirmation')
    if type(create_missing_games) is not bool:
        raise TypeError('create_missing_games must be a boolean')
    if type(development_mode) is not bool:
        raise TypeError('development_mode must be a boolean')
    src = _verify_source(draft)
    db_path = Path(database_path).expanduser().resolve(strict=True)
    if db_path == src:
        raise ValueError('Source spreadsheet and database must differ')
    backup = PreImportBackup(db_path, backup_directory)
    with closing(sqlite3.connect(db_path, timeout=10)) as db:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA busy_timeout=10000')
        try:
            db.execute('BEGIN IMMEDIATE')
            validate_binding_schema(db)
            _check_core(db)
            if not _existing_schema_is_ours(db):
                raise RuntimeError('Foreign package tables exist; stop rather than altering them')
            # Check which packages of this exact source already exist, before backup.
            existing = { (name, plat): pid for pid,name,plat in db.execute(
                "SELECT id,package_name,platform FROM archive_packages WHERE source_sha256=?",
                (draft.source_sha256,))} if db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='archive_packages'").fetchone() else {}
            # Idempotent rerun: cannot silently add partially overlapping source snapshots.
            expected = {(p.name,p.platform) for p in draft.report.proposals}
            if existing and set(existing) != expected:
                raise ValueError('Partial package import detected; manual reconciliation required')
            if existing:
                for pkg in draft.report.proposals:
                    pid = existing[(pkg.name,pkg.platform)]
                    record = db.execute('SELECT evidence,storage_relationship,source_rows_json FROM archive_packages WHERE id=?',
                                        (pid,)).fetchone()
                    if record != (pkg.evidence, pkg.storage_relationship, json.dumps(pkg.source_rows)):
                        raise ValueError('Previously imported package differs from current proposal')
                    bound = matches_source_bindings(db, pkg, pid, draft.source_sha256, src.stem)
                    if bound is False or (bound is None and not matches_legacy_alias_members(db, pkg, pid)):
                        raise ValueError('Previously imported package members differ; manual reconciliation required')
                db.rollback()
                return PackageImportResult(0,0,0,0,0,len(existing),None)
            if not draft.report.proposals:
                db.rollback()
                return PackageImportResult(0,0,0,0,0,0,None)
            plan = _preview(db, draft)
            if not plan.ready:
                raise ValueError('Package relationships contain ambiguity: '+ '; '.join(plan.conflicts))
            if not create_missing_games and any(m.action in ('create_game', 'add_version') for m in plan.members):
                raise ValueError('Some game versions are missing; create them through the library importer first, or explicitly authorize creation')
            backup_path = backup.create_backup()
            _verify_source(draft)
            _create_tables(db)
            created_games = added_versions = reused_versions = linked = 0
            # Track newly created title+console versions from earlier packages.
            resolved: dict[tuple[str,str], str] = {}
            new_title_games: dict[str,str] = {}
            for pkg in draft.report.proposals:
                package_id = str(uuid4())
                db.execute('''INSERT INTO archive_packages
                    (id, package_name, platform, evidence, storage_relationship,
                    source_sha256,source_file,source_rows_json)
                    VALUES(?,?,?,?,?,?,?,?)''',
                    (package_id,pkg.name,pkg.platform,pkg.evidence,pkg.storage_relationship,
                     draft.source_sha256,str(src),json.dumps(pkg.source_rows)))
                for member in pkg.members:
                    key = (_norm(member.game_title),_norm(member.platform))
                    version_id = resolved.get(key)
                    if version_id is None:
                        item = _resolve_member(db,pkg,member.game_title,member.source_row)
                        if item.action == 'manual_review':
                            raise ValueError('Ambiguous game identity during import')
                        if item.action == 'create_game':
                            if not create_missing_games:
                                raise ValueError('Missing game; authorization required')
                            game_id = new_title_games.get(key[0], str(uuid4()))
                            if key[0] not in new_title_games:
                                db.execute('INSERT INTO games(id,title) VALUES (?,?)', (game_id,member.game_title))
                                created_games += 1
                            new_title_games[key[0]] = game_id
                            version_id = str(uuid4())
                            db.execute('''INSERT INTO game_versions(id,game_id,platform,is_preferred)
                                         VALUES(?,?,?,1)''',(version_id,game_id,member.platform))
                        elif item.action == 'add_version':
                            if not create_missing_games:
                                raise ValueError('Missing version; authorization required')
                            version_id = str(uuid4())
                            db.execute('''INSERT INTO game_versions(id,game_id,platform,is_preferred)
                                          VALUES(?,?,?,0)''',(version_id,item.game_id,member.platform))
                            added_versions += 1
                        else:
                            version_id = item.version_id
                            reused_versions += 1
                        resolved[key] = version_id
                    db.execute('''INSERT INTO archive_package_members
                           (package_id,version_id,source_row,original_status)
                           VALUES (?,?,?,?)''',
                           (package_id,version_id,member.source_row,member.original_status))
                    save_source_binding(db, package_id=package_id, version_id=version_id,
                                        source_sha256=draft.source_sha256, worksheet=src.stem,
                                        member=member, development_mode=development_mode)
                    linked += 1
            if db.execute('PRAGMA foreign_key_check').fetchone():
                raise ValueError('Package import would create invalid foreign keys')
            db.commit()
            return PackageImportResult(len(draft.report.proposals),created_games,
                                       added_versions,reused_versions,linked,0,str(backup_path))
        except BaseException:
            db.rollback()
            raise


def read_package_tree(database_path: str | Path) -> tuple[dict, ...]:
    """Read-only parent/children records for a future expandable Qt grid."""
    path=Path(database_path).expanduser().resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        db.execute('PRAGMA query_only=ON')
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive_packages'").fetchone() is None:
            return ()
        packages=[]
        for pid,name,platform,evidence,storage in db.execute('''
             SELECT id,package_name,platform,evidence,storage_relationship
             FROM archive_packages ORDER BY package_name COLLATE NOCASE, platform'''):
            children=[{'game_id':gid,'version_id':vid,'title':title,'platform':vplat,
                       'source_row':row,'original_status':status} for gid,vid,title,vplat,row,status in db.execute('''
                SELECT g.id,v.id,g.title,v.platform,pm.source_row,pm.original_status
                FROM archive_package_members pm
                JOIN game_versions v ON v.id=pm.version_id
                JOIN games g ON g.id=v.game_id
                WHERE pm.package_id=? ORDER BY g.title COLLATE NOCASE''',(pid,))]
            packages.append({'id':pid,'name':name,'platform':platform,
                             'evidence':evidence,'storage_relationship':storage,
                             'children':children})
        return tuple(packages)


def packages_for_game(database_path: str | Path, game_id: str) -> tuple[dict,...]:
    """Read-only 'included in collection' cross-references for one logical game."""
    path=Path(database_path).expanduser().resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive_packages'").fetchone() is None:
            return ()
        return tuple({'package_id':pid,'name':name,'platform':platform} for pid,name,platform in db.execute('''
            SELECT DISTINCT p.id,p.package_name,p.platform
            FROM archive_packages p
            JOIN archive_package_members pm ON pm.package_id=p.id
            JOIN game_versions v ON v.id=pm.version_id
            WHERE v.game_id=? ORDER BY p.package_name COLLATE NOCASE''',(game_id,)))
