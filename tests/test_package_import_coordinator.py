"""End-to-end atomic game + package membership tests; disposable SQLite only."""
from pathlib import Path
import csv
import sqlite3
import pytest

from game_archive_manager.library.package_intelligence import HEADINGS
from game_archive_manager.library.package_database import read_package_tree, packages_for_game
from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.transactional_import import ImportDecision, execute_approved_import
from game_archive_manager.library.package_import_coordinator import (
    prepare_package_approval, execute_package_aware_import,
)


def row(title, platform='PS3', group='', covered='', count='1', storage='Yes', status='No'):
    return [title,platform,group,covered,count,storage,status]


def build(tmp_path, rows):
    source = tmp_path/'source.csv'
    with source.open('w',newline='',encoding='utf-8') as f:
        w=csv.writer(f);w.writerow(HEADINGS);w.writerows(rows)
    db = tmp_path/'library.sqlite3'
    with sqlite3.connect(db) as conn:
        conn.executescript("""
            PRAGMA foreign_keys=ON;
            PRAGMA user_version=1;
            CREATE TABLE games(id TEXT PRIMARY KEY,title TEXT NOT NULL);
            CREATE TABLE game_versions(
                id TEXT PRIMARY KEY,game_id TEXT NOT NULL REFERENCES games(id),
                platform TEXT NOT NULL,edition TEXT NOT NULL DEFAULT '',
                is_preferred INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE digital_records(
                version_id TEXT PRIMARY KEY REFERENCES game_versions(id),
                origin TEXT NOT NULL CHECK(origin IN ('imported','application')),
                file_path TEXT,size_bytes INTEGER,sha256 TEXT,verified_at TEXT,
                archived_at TEXT,hash_matched INTEGER);
            CREATE TABLE digital_events(
                event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                version_id TEXT REFERENCES game_versions(id),origin TEXT,
                recorded_at TEXT,file_path TEXT,size_bytes INTEGER,sha256 TEXT,
                hash_matched INTEGER);
        """)
    plan = prepare_import(source)
    assert len(plan.rows)==len(rows)
    return plan,db,source


def run(plan, db, choices, **kwargs):
    return execute_package_aware_import(plan, choices, database_path=db,
                                        backup_directory=db.parent/'backups', **kwargs)


def counts(db):
    with sqlite3.connect(db) as c:
        return tuple(c.execute(f'SELECT count(*) FROM {table}').fetchone()[0]
                     for table in ('games','game_versions','archive_packages','archive_package_members'))


def test_repeated_group_joins_existing_imported_games_atomically(tmp_path):
    plan, db, _ = build(tmp_path,[row('First',group='Pack'),row('Second',group='Pack')])
    pre=prepare_package_approval(plan)
    assert pre.ready and pre.collection_rows==()
    assert counts_without_packages(db)==(0,0)
    r=run(plan,db,[ImportDecision(2,'create_game'),ImportDecision(3,'create_game')],
          confirmed=True,approve_packages=True)
    assert (r.games.created_games,r.created_packages,r.linked_members,r.package_created_games)==(2,1,2,0)
    assert counts(db)==(2,2,1,2)
    assert Path(r.games.backup_path).exists()
    assert sorted(x['title'] for x in read_package_tree(db)[0]['children'])==['First','Second']


def counts_without_packages(db):
    with sqlite3.connect(db) as c:
        return tuple(c.execute(f'SELECT count(*) FROM {t}').fetchone()[0] for t in ('games','game_versions'))


def test_explicit_collection_skipped_as_game_children_created(tmp_path):
    plan,db,_ = build(tmp_path,[row('Trilogy',covered='Alpha | Beta | Gamma',count='3',status='Yes')])
    assert prepare_package_approval(plan).collection_rows==(2,)
    r=run(plan,db,[ImportDecision(2,'skip')],confirmed=True,approve_packages=True)
    assert (r.games.skipped,r.package_created_games,r.created_packages,r.linked_members)==(1,3,1,3)
    assert counts(db)==(3,3,1,3)
    with sqlite3.connect(db) as c:
        assert not c.execute("SELECT 1 FROM games WHERE title='Trilogy'").fetchone()
        assert c.execute("SELECT count(*) FROM digital_records WHERE origin='imported'").fetchone()[0]==3
        assert c.execute('PRAGMA foreign_key_check').fetchall()==[]


def test_explicit_container_missing_game_row_is_made_once(tmp_path):
    plan,db,_=build(tmp_path,[row('Bundle',covered='Alpha | Beta',count='2'),row('Alpha')])
    r=run(plan,db,[ImportDecision(2,'skip'),ImportDecision(3,'create_game')],confirmed=True,approve_packages=True)
    assert r.games.created_games==1 and r.package_created_games==1
    assert {x['title'] for x in read_package_tree(db)[0]['children']}=={'Alpha','Beta'}


def test_package_member_can_be_existing_version(tmp_path):
    plan,db,_=build(tmp_path,[row('Bundle',covered='Alpha | Beta',count='2')])
    with sqlite3.connect(db) as c:
        c.execute("INSERT INTO games(id,title) VALUES('ga','Alpha')")
        c.execute("INSERT INTO game_versions(id,game_id,platform,is_preferred) VALUES('v1','ga','PS3',1)")
    r=run(plan,db,[ImportDecision(2,'skip')],confirmed=True,approve_packages=True)
    assert r.package_created_games==1 and counts(db)==(2,2,1,2)
    assert packages_for_game(db,'ga')[0]['name']=='Bundle'


def test_repeated_group_respects_manual_alias_match_and_reimport(tmp_path):
    plan,db,_=build(tmp_path,[row('Store Title A',group='Shared Group'),
                               row('Another Game',group='Shared Group')])
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO games(id,title) VALUES('existing','Actual Game A')")
        conn.execute("INSERT INTO game_versions(id,game_id,platform,is_preferred) "
                     "VALUES('existing_version','existing','PS3',1)")
    approvals=[ImportDecision(2,'use_version',version_id='existing_version'),
               ImportDecision(3,'create_game')]
    result=run(plan,db,approvals,confirmed=True,approve_packages=True)
    assert result.package_created_games==0 and result.created_packages==1
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT 1 FROM games WHERE title='Store Title A'").fetchone() is None
        assert conn.execute("SELECT count(*) FROM archive_package_members "
                            "WHERE version_id='existing_version'").fetchone()[0]==1
    again=run(plan,db,approvals,confirmed=True,approve_packages=True)
    assert again.previously_imported_packages==1 and again.games.backup_path is None


def test_parent_row_cannot_be_imported_as_game(tmp_path):
    plan,db,_=build(tmp_path,[row('Bundle',covered='Alpha | Beta',count='2')])
    before=db.read_bytes()
    with pytest.raises(ValueError,match='multi-game mapping|excluded as a single game'):
        run(plan,db,[ImportDecision(2,'create_game')],confirmed=True,approve_packages=True)
    assert db.read_bytes()==before and not (tmp_path/'backups').exists()


def test_repeated_group_skipped_child_is_not_silently_recreated(tmp_path):
    plan,db,_=build(tmp_path,[row('A',group='Pair'),row('B',group='Pair')])
    with pytest.raises(ValueError,match='Skipped game row'):
        run(plan,db,[ImportDecision(2,'skip'),ImportDecision(3,'create_game')],confirmed=True,approve_packages=True)
    assert counts_without_packages(db)==(0,0)


def test_requires_both_explicit_consents(tmp_path):
    plan,db,_=build(tmp_path,[row('Bundle',covered='Alpha | Beta',count='2')])
    before=db.read_bytes()
    for args in ({}, {'confirmed':True}, {'approve_packages':True}):
        with pytest.raises(PermissionError):run(plan,db,[ImportDecision(2,'skip')],**args)
    assert db.read_bytes()==before and not (tmp_path/'backups').exists()


def test_source_changed_after_review_aborts_without_backup(tmp_path):
    plan,db,src=build(tmp_path,[row('Bundle',covered='Alpha | Beta',count='2')])
    src.write_text(src.read_text()+'\n',encoding='utf-8')
    with pytest.raises(ValueError,match='changed'):
        run(plan,db,[ImportDecision(2,'skip')],confirmed=True,approve_packages=True)
    assert counts_without_packages(db)==(0,0)


def test_ambiguous_existing_title_rolls_back_original_game_import(tmp_path):
    plan,db,_=build(tmp_path,[row('Bundle',covered='Alpha | Beta',count='2'),row('New Game')])
    with sqlite3.connect(db) as c:
        for game_id in ('a','b'):
            c.execute('INSERT INTO games(id,title) VALUES (?,?)',(game_id,'Alpha'))
            c.execute('INSERT INTO game_versions(id,game_id,platform,is_preferred) VALUES(?,?,?,1)',(game_id+'v',game_id,'PS2'))
    with pytest.raises(ValueError,match='Ambiguous logical game'):
        run(plan,db,[ImportDecision(2,'skip'),ImportDecision(3,'create_game')],confirmed=True,approve_packages=True)
    with sqlite3.connect(db) as c:
        assert c.execute('SELECT count(*) FROM games').fetchone()[0]==2
        assert c.execute("SELECT 1 FROM sqlite_master WHERE name='archive_packages'").fetchone() is None
        assert c.execute("SELECT 1 FROM spreadsheet_import_rows WHERE title_snapshot='New Game'").fetchone() is None if c.execute("SELECT 1 FROM sqlite_master WHERE name='spreadsheet_import_rows'").fetchone() else True


def test_repeat_same_source_is_idempotent(tmp_path):
    plan,db,_=build(tmp_path,[row('A',group='Pair'),row('B',group='Pair')])
    ds=[ImportDecision(2,'create_game'),ImportDecision(3,'create_game')]
    run(plan,db,ds,confirmed=True,approve_packages=True)
    r=run(plan,db,ds,confirmed=True,approve_packages=True)
    assert r.previously_imported_packages==1 and r.created_packages==0
    assert r.games.already_imported==2 and counts(db)==(2,2,1,2)
    assert r.games.backup_path is None  # Pure re-import cannot rotate last good backup.


def test_only_standalone_release_aliases_are_not_packages(tmp_path):
    plan,db,_=build(tmp_path,[row('The Dark Spire',group='Dark Spire, The')])
    assert not prepare_package_approval(plan).ready
    with pytest.raises(ValueError,match='No safe package proposals'):
        run(plan,db,[ImportDecision(2,'create_game')],confirmed=True,approve_packages=True)


def test_callback_exception_rolls_back_base_transaction(tmp_path):
    plan,db,_=build(tmp_path,[row('Standalone')])
    def fail(_db):
        raise RuntimeError('Simulated package failure')
    with pytest.raises(RuntimeError,match='Simulated package failure'):
        execute_approved_import(plan,[ImportDecision(2,'create_game')],database_path=db,
                                backup_directory=tmp_path/'backups',in_transaction_extension=fail)
    assert counts_without_packages(db)==(0,0)


def test_callback_runs_even_when_all_base_rows_were_skipped(tmp_path):
    plan,db,_=build(tmp_path,[row('Standalone')])
    # Test the narrowly extended original importer independent of package parser.
    called=[]
    def visit(conn):
        conn.execute('INSERT INTO games(id,title) VALUES (?,?)',('g1','Extra'))
        called.append(True)
    r=execute_approved_import(plan,[ImportDecision(2,'skip')],database_path=db,
                              backup_directory=tmp_path/'backups',in_transaction_extension=visit)
    assert called==[True] and r.backup_path
    assert counts_without_packages(db)==(1,0)


def test_master_source_package_preview(master_archive_test_csv):
    plan=prepare_import(master_archive_test_csv)
    approval=prepare_package_approval(plan)
    assert approval.ready
    assert len(approval.report.proposals)==18
    assert sum(len(p.members) for p in approval.report.proposals)==56
    assert len(approval.collection_rows)==13
