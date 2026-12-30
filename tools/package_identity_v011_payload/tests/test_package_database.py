"""Package DB extension: genuine SQLite and backup/rollback tests; no user files."""
from dataclasses import replace
from pathlib import Path
import csv
import json
import sqlite3

import pytest

from game_archive_manager.library.package_database import (
    prepare_package_draft, preview_package_import, apply_approved_packages,
    read_package_tree, packages_for_game,
)
from game_archive_manager.library.package_intelligence import HEADINGS


def source_file(tmp_path, entries):
    src = tmp_path/'source.csv'
    with src.open('w',encoding='utf-8',newline='') as f:
        w=csv.writer(f);w.writerow(HEADINGS)
        for x in entries:w.writerow(x)
    return src


def row(title, platform='PS3', group='', covered='', count='1', storage='Yes', status='No'):
    return (title,platform,group,covered,count,storage,status)


def database(tmp_path, *games):
    path=tmp_path/'library.sqlite3'
    with sqlite3.connect(path) as db:
        db.executescript('''
            PRAGMA foreign_keys=ON;
            PRAGMA user_version=1;
            CREATE TABLE games(id TEXT PRIMARY KEY, title TEXT NOT NULL);
            CREATE TABLE game_versions(
                id TEXT PRIMARY KEY,game_id TEXT NOT NULL REFERENCES games(id),
                platform TEXT NOT NULL, edition TEXT NOT NULL DEFAULT '',
                is_preferred INTEGER NOT NULL DEFAULT 0
            );
        ''')
        for gid,title,vid,plat,edition in games:
            db.execute('INSERT OR IGNORE INTO games(id,title) VALUES (?,?)',(gid,title))
            db.execute('INSERT INTO game_versions(id,game_id,platform,edition,is_preferred) VALUES (?,?,?,?,0)',
                       (vid,gid,plat,edition))
    return path


def approve(src,db,*,create=True):
    d=prepare_package_draft(src)
    return apply_approved_packages(d,db,db.parent/'backups',confirmed=True,create_missing_games=create)


def test_missing_confirmation_does_not_touch_database_or_backup(tmp_path):
    src=source_file(tmp_path,[row('Bundle',covered='A | B',count='2')]); db=database(tmp_path)
    before=db.read_bytes()
    with pytest.raises(PermissionError):apply_approved_packages(prepare_package_draft(src),db,tmp_path/'backups')
    assert db.read_bytes()==before and not (tmp_path/'backups').exists()


def test_package_only_dry_preview_does_not_touch_database(tmp_path):
    src=source_file(tmp_path,[row('Bundle',covered='A | B',count='2')]); db=database(tmp_path)
    old=db.read_bytes()
    view=preview_package_import(prepare_package_draft(src),db)
    assert view.ready and view.package_count==1 and view.totals()['create_game']==2
    assert db.read_bytes()==old and not (tmp_path/'backups').exists()


def test_explicit_bundle_is_parent_not_a_fake_game(tmp_path):
    src=source_file(tmp_path,[row('Gunvolt Trilogy','PS5',covered='Gunvolt | Gunvolt 2 | Gunvolt 3',count='3')]); db=database(tmp_path)
    result=approve(src,db)
    assert (result.created_packages,result.created_games,result.linked_members)==(1,3,3)
    assert result.backup_path and Path(result.backup_path).exists()
    with sqlite3.connect(db) as c:
        assert c.execute('select count(*) from games').fetchone()[0]==3
        assert not c.execute("select 1 from games where title='Gunvolt Trilogy'").fetchone()
        assert c.execute('PRAGMA foreign_key_check').fetchall()==[]
    tree=read_package_tree(db)
    assert tree[0]['name']=='Gunvolt Trilogy'
    assert {x['title'] for x in tree[0]['children']}=={'Gunvolt','Gunvolt 2','Gunvolt 3'}
    assert tree[0]['storage_relationship']=='shared_candidate'


def test_repeated_column_i_group_does_not_deduplicate_storage(tmp_path):
    src=source_file(tmp_path,[row('Game 1',group='Series',storage='Yes'),row('Game 2',group='Series',storage='Yes')]);db=database(tmp_path)
    r=approve(src,db);assert r.created_packages==1 and r.linked_members==2
    assert read_package_tree(db)[0]['storage_relationship']=='separate_or_unknown'


def test_exact_existing_version_is_reused(tmp_path):
    src=source_file(tmp_path,[row('Collection',covered='Game A | Game B',count='2')]);db=database(tmp_path,('a','Game A','av','PS3',''))
    r=approve(src,db)
    assert r.created_games==1 and r.reused_versions==1 and r.added_versions==0
    assert packages_for_game(db,'a')[0]['name']=='Collection'
    assert len(read_package_tree(db)[0]['children'])==2


def test_existing_title_different_console_adds_version(tmp_path):
    src=source_file(tmp_path,[row('Collection','PS5',covered='Game A | Game B',count='2')]);db=database(tmp_path,('a','Game A','av','PS3',''))
    r=approve(src,db)
    assert r.created_games==1 and r.added_versions==1
    with sqlite3.connect(db) as conn:
        assert {r[0] for r in conn.execute("select platform from game_versions where game_id='a'")}=={'PS3','PS5'}


def test_existing_edition_variant_requires_review(tmp_path):
    src=source_file(tmp_path,[row('Bundle',covered='Group | Other',count='2')]);db=database(tmp_path,('a','Group','av','PS3','GOTY'))
    preview=preview_package_import(prepare_package_draft(src),db)
    assert not preview.ready
    assert preview.totals()['manual_review']==1
    with pytest.raises(ValueError,match='ambiguity'):approve(src,db)
    assert not (tmp_path/'backups').exists()


def test_existing_multiple_games_same_title_requires_review(tmp_path):
    src=source_file(tmp_path,[row('Bundle',covered='Group | Other',count='2')]);db=database(tmp_path,('a','Group','av','PS3',''),('b','Group','bv','PS2',''))
    preview=preview_package_import(prepare_package_draft(src),db)
    assert not preview.ready
    with pytest.raises(ValueError,match='ambiguity'):approve(src,db)


def test_conflicting_group_console_blocks_before_backup(tmp_path):
    src=source_file(tmp_path,[row('A','PS3','Collection'),row('B','PS5','Collection')]);db=database(tmp_path)
    assert not preview_package_import(prepare_package_draft(src),db).ready
    with pytest.raises(ValueError):approve(src,db)
    assert not (tmp_path/'backups').exists()


def test_create_missing_restriction_requires_approval(tmp_path):
    src=source_file(tmp_path,[row('Bundle',covered='A | B',count='2')]);db=database(tmp_path)
    with pytest.raises(ValueError,match='missing'):approve(src,db,create=False)
    assert not (tmp_path/'backups').exists()


def test_source_changes_after_review_block(tmp_path):
    src=source_file(tmp_path,[row('Bundle',covered='A | B',count='2')]);db=database(tmp_path)
    d=prepare_package_draft(src)
    src.write_text(src.read_text()+'\n',encoding='utf-8')
    with pytest.raises(ValueError,match='changed'):apply_approved_packages(d,db,tmp_path/'backups',confirmed=True,create_missing_games=True)
    assert not (tmp_path/'backups').exists()


def test_tampered_proposal_blocked(tmp_path):
    src=source_file(tmp_path,[row('Bundle',covered='A | B',count='2')]);db=database(tmp_path)
    d=prepare_package_draft(src)
    other=replace(d,report=replace(d.report,proposals=()))
    with pytest.raises(ValueError,match='changed'):apply_approved_packages(other,db,tmp_path/'backups',confirmed=True,create_missing_games=True)


def test_import_idempotent_and_no_backup_overwrite_on_rerun(tmp_path):
    src=source_file(tmp_path,[row('Collection',covered='A | B',count='2')]);db=database(tmp_path)
    first=approve(src,db);backup=Path(first.backup_path); bytes_before=backup.read_bytes()
    second=approve(src,db)
    assert second.already_imported==1 and second.backup_path is None
    assert bytes_before==backup.read_bytes() and len(read_package_tree(db))==1


def test_reuse_same_version_across_packages(tmp_path):
    src=source_file(tmp_path,[row('Package 1',covered='A | B',count='2'),row('Package 2',covered='A | C',count='2')]);db=database(tmp_path)
    r=approve(src,db)
    assert r.created_games==3 and r.linked_members==4 and r.created_packages==2
    with sqlite3.connect(db) as c:
        assert c.execute('select count(*) from game_versions').fetchone()[0]==3


def test_rollback_on_failing_insert_does_not_create_partial_package(tmp_path,monkeypatch):
    src=source_file(tmp_path,[row('Bundle',covered='A | B',count='2')]);db=database(tmp_path)
    # Existing package tables with a trigger that aborts on the second member insertion.
    from game_archive_manager.library.package_database import _create_tables
    with sqlite3.connect(db) as c:
        _create_tables(c)
        c.execute('''CREATE TRIGGER deny_second BEFORE INSERT ON archive_package_members
                     WHEN (SELECT COUNT(*) FROM archive_package_members)>0
                     BEGIN SELECT RAISE(ABORT,'injected failure'); END''')
    with pytest.raises(sqlite3.IntegrityError,match='injected failure'):approve(src,db)
    with sqlite3.connect(db) as c:
        assert c.execute('select count(*) from archive_packages').fetchone()[0]==0
        assert c.execute('select count(*) from games').fetchone()[0]==0
        assert c.execute('select count(*) from game_versions').fetchone()[0]==0
    assert (tmp_path/'backups'/'master_library.pre_import.sqlite3').exists()


def test_foreign_named_table_never_overwritten(tmp_path):
    src=source_file(tmp_path,[row('Bundle',covered='A | B',count='2')]);db=database(tmp_path)
    with sqlite3.connect(db) as c:c.execute('create table archive_packages (foreign_key TEXT)')
    with pytest.raises(RuntimeError,match='Foreign'):approve(src,db)
    assert not (tmp_path/'backups').exists()


def test_readers_empty_before_extension(tmp_path):
    db=database(tmp_path)
    assert read_package_tree(db)==()
    assert packages_for_game(db,'missing')==()


def test_source_status_kept_without_invented_hash(tmp_path):
    src=source_file(tmp_path,[row('Bundle',covered='A | B',count='2',status='Yes')]);db=database(tmp_path)
    approve(src,db)
    assert all(child['original_status']=='Yes' for child in read_package_tree(db)[0]['children'])
    with sqlite3.connect(db) as c:
        assert not c.execute("select 1 from sqlite_master where name='digital_records'").fetchone()


def test_source_and_database_unmodified_in_preview(tmp_path):
    src=source_file(tmp_path,[row('Collection',covered='A | B',count='2')]);db=database(tmp_path)
    old_src=src.read_bytes(); old_db=db.read_bytes()
    for _ in range(3): preview_package_import(prepare_package_draft(src),db)
    assert src.read_bytes()==old_src and db.read_bytes()==old_db


def test_standalone_release_label_never_creates_fake_package(tmp_path):
    src=source_file(tmp_path,[row('Game A',group='Mega Collection')]);db=database(tmp_path)
    result=approve(src,db)
    assert result.created_packages==0 and result.created_games==0
    assert read_package_tree(db)==()
    with sqlite3.connect(db) as c:
        assert c.execute('SELECT COUNT(*) FROM games').fetchone()[0]==0


def test_no_packages_means_no_changes(tmp_path):
    src=source_file(tmp_path,[row('Game A')]);db=database(tmp_path)
    result=approve(src,db)
    assert result.created_packages==0 and result.backup_path is None


def test_different_source_works_independently(tmp_path):
    src=source_file(tmp_path,[row('Pack One',covered='One | Two',count='2')]);db=database(tmp_path)
    a=approve(src,db)
    src.write_text(src.read_text().replace('Pack One','Pack Two'),encoding='utf-8')
    b=approve(src,db)
    assert a.created_packages==1 and b.created_packages==1
    assert len(read_package_tree(db))==2


def test_invalid_master_schema_blocks(tmp_path):
    src=source_file(tmp_path,[row('One',group='Pack One')]);db=database(tmp_path)
    with sqlite3.connect(db) as c:c.execute('PRAGMA user_version=99')
    with pytest.raises(RuntimeError,match='schema'):preview_package_import(prepare_package_draft(src),db)


def test_read_only_cross_references(tmp_path):
    src=source_file(tmp_path,[row('Pack 1',covered='A | B',count='2'),
                              row('Pack 2',covered='A | C',count='2')]);db=database(tmp_path)
    approve(src,db)
    with sqlite3.connect(db) as c:gid=c.execute("select id from games where title='A'").fetchone()[0]
    assert {x['name'] for x in packages_for_game(db,gid)}=={'Pack 1','Pack 2'}
