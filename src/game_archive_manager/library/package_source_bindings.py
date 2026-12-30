"""Development-only immutable source-to-version evidence for package imports.

No implicit initialization, legacy backfill or core schema-version migration.
Readers may validate existing bindings; creation requires explicit development
opt-in inside the caller's already-backed-up transaction.
"""
import sqlite3

from .title_aliases import source_game_ids

_OWNER = 'game_archive_manager.package_source_bindings'
_DDL = {
    'gam_package_binding_metadata': '''CREATE TABLE gam_package_binding_metadata (
        singleton INTEGER PRIMARY KEY CHECK(singleton=1),
        owner TEXT NOT NULL,
        schema_version INTEGER NOT NULL CHECK(schema_version=1)
    )''',
    'gam_package_source_bindings': '''CREATE TABLE gam_package_source_bindings (
        package_id TEXT NOT NULL REFERENCES archive_packages(id) ON DELETE RESTRICT,
        version_id TEXT NOT NULL REFERENCES game_versions(id) ON DELETE RESTRICT,
        source_sha256 TEXT NOT NULL,
        worksheet TEXT NOT NULL,
        source_row INTEGER NOT NULL,
        source_title TEXT NOT NULL,
        source_platform TEXT NOT NULL,
        original_status TEXT NOT NULL,
        PRIMARY KEY(package_id,version_id)
    )''',
}
_TRIGGERS = {
    'gam_package_binding_no_update': '''CREATE TRIGGER gam_package_binding_no_update
        BEFORE UPDATE ON gam_package_source_bindings
        BEGIN SELECT RAISE(ABORT,'Package source bindings are immutable'); END''',
    'gam_package_binding_no_delete': '''CREATE TRIGGER gam_package_binding_no_delete
        BEFORE DELETE ON gam_package_source_bindings
        BEGIN SELECT RAISE(ABORT,'Package source bindings are immutable'); END''',
}


def _sql(value):
    return ' '.join(value.split()).casefold()


def validate_binding_schema(db: sqlite3.Connection) -> bool:
    expected = _DDL | _TRIGGERS
    actual = {name: sql for name, sql in db.execute(
        "SELECT name,sql FROM sqlite_master WHERE name IN (?,?,?,?)", tuple(expected))}
    if not actual:
        return False
    if set(actual) != set(expected) or any(_sql(actual[k]) != _sql(expected[k]) for k in expected):
        raise ValueError('Foreign or incomplete package source binding extension')
    if [tuple(r) for r in db.execute('SELECT singleton,owner,schema_version FROM gam_package_binding_metadata')] != [(1,_OWNER,1)]:
        raise ValueError('Unknown package source binding owner/version')
    return True


def _initialize(db, development_mode):
    if development_mode is not True:
        raise PermissionError('Package source binding writes require explicit development mode')
    if not db.in_transaction:
        raise RuntimeError('Package source bindings require the backed-up caller transaction')
    if validate_binding_schema(db):
        return
    for sql in _DDL.values():
        db.execute(sql)
    for sql in _TRIGGERS.values():
        db.execute(sql)
    db.execute('INSERT INTO gam_package_binding_metadata VALUES (1,?,1)', (_OWNER,))


def save_source_binding(db, *, package_id, version_id, source_sha256, worksheet,
                        member, development_mode=False):
    if development_mode is not True:
        return
    _initialize(db, development_mode)
    db.execute('''INSERT INTO gam_package_source_bindings
        (package_id,version_id,source_sha256,worksheet,source_row,source_title,
         source_platform,original_status) VALUES (?,?,?,?,?,?,?,?)''',
        (package_id,version_id,source_sha256,worksheet,member.source_row,
         member.game_title,member.platform,member.original_status))


def matches_source_bindings(db, proposal, package_id, source_sha256, worksheet):
    """True/False for owned bindings, None when this legacy package has none."""
    if not validate_binding_schema(db):
        return None
    saved = db.execute('''SELECT version_id,source_sha256,worksheet,source_row,
        source_title,source_platform,original_status FROM gam_package_source_bindings
        WHERE package_id=?''', (package_id,)).fetchall()
    if not saved:
        return None
    expected = sorted((source_sha256,worksheet,m.source_row,m.game_title,m.platform,m.original_status)
                      for m in proposal.members)
    if sorted(tuple(row[1:]) for row in saved) != expected:
        return False
    current = sorted(db.execute('''SELECT pm.version_id,pm.source_row,v.platform,pm.original_status
        FROM archive_package_members pm JOIN game_versions v ON v.id=pm.version_id
        WHERE pm.package_id=?''', (package_id,)).fetchall())
    intended = sorted((r[0],r[3],r[5],r[6]) for r in saved)
    return current == intended


def matches_legacy_alias_members(db, proposal, package_id) -> bool:
    """Prove the current member IDs using unique reviewed source identity only.

    The caller independently verifies the original source hash/proposal/package
    provenance. Multiple canonical/alias owners or version editions require review.
    This deliberately writes no guessed binding/backfill.
    """
    expected = []
    for member in proposal.members:
        owners = source_game_ids(db, member.game_title, member.platform)
        if len(owners) != 1:
            return False
        owner = next(iter(owners))
        versions = db.execute('''SELECT id,platform,edition FROM game_versions
            WHERE game_id=?''', (owner,)).fetchall()
        versions = [v for v in versions if ' '.join(v[1].casefold().split()) ==
                    ' '.join(member.platform.casefold().split())]
        if len(versions) != 1 or versions[0][2]:
            return False
        expected.append((member.source_row,versions[0][0],member.original_status))
    current = db.execute('''SELECT source_row,version_id,original_status
        FROM archive_package_members WHERE package_id=?''', (package_id,)).fetchall()
    return sorted(current) == sorted(expected)


def package_member_rename_requires_alias(db, game_id) -> bool:
    """Legacy covered-member identity needs its reviewed original-name alias."""
    columns = {r[1] for r in db.execute('PRAGMA table_info(archive_packages)')}
    if not {'evidence','source_sha256','source_rows_json','source_file'}.issubset(columns):
        return False
    has_bindings = validate_binding_schema(db)
    for package_id, version_id in db.execute('''SELECT pm.package_id,pm.version_id
        FROM archive_package_members pm JOIN archive_packages p ON p.id=pm.package_id
        JOIN game_versions v ON v.id=pm.version_id
        WHERE v.game_id=? AND p.evidence='explicit_column_c' ''', (game_id,)):
        if not has_bindings or not db.execute('''SELECT 1 FROM gam_package_source_bindings
                WHERE package_id=? AND version_id=?''', (package_id,version_id)).fetchone():
            return True
    return False
