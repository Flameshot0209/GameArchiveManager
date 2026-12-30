"""Regression cases for standalone release aliases vs genuine collections."""
import csv
import sqlite3

from game_archive_manager.library.package_intelligence import HEADINGS, analyze_csv
from game_archive_manager.library.package_database import (
    prepare_package_draft, apply_approved_packages, read_package_tree,
)


def _source(tmp_path, rows):
    path = tmp_path / 'master.csv'
    with path.open('w', encoding='utf-8', newline='') as stream:
        out = csv.writer(stream)
        out.writerow(HEADINGS)
        out.writerows(rows)
    return path


def _db(tmp_path):
    path = tmp_path / 'test.sqlite3'
    with sqlite3.connect(path) as db:
        db.executescript('''
        PRAGMA foreign_keys=ON;
        PRAGMA user_version=1;
        CREATE TABLE games(id TEXT PRIMARY KEY, title TEXT NOT NULL);
        CREATE TABLE game_versions(
            id TEXT PRIMARY KEY, game_id TEXT NOT NULL REFERENCES games(id),
            platform TEXT NOT NULL, edition TEXT NOT NULL DEFAULT '',
            is_preferred INTEGER NOT NULL DEFAULT 0);
        ''')
    return path


def test_mix_of_collection_and_standalone_alias_imports_only_collection(tmp_path):
    source = _source(tmp_path, [
        ['Collection','PS4','','A | B','2','Yes','No'],
        ['The Dark Spire','DS','Dark Spire, The','The Dark Spire','1','Yes','Yes'],
        ['The Legend of Zelda','GBA','Classic NES Series: The Legend of Zelda',
         'The Legend of Zelda','1','Yes','Yes'],
        ['de Blob 2 (DS version)','DS','de Blob 2','de Blob 2 (DS version)',
         '1','Yes','Yes'],
    ])
    report = analyze_csv(source)
    assert report.summary()['auto_approvable_package_relationships'] == 1
    assert report.summary()['single_column_i_labels'] == 3
    assert {x.display_title for x in report.standalone_releases} == {
        'The Dark Spire', 'The Legend of Zelda', 'de Blob 2'
    }
    db = _db(tmp_path)
    result = apply_approved_packages(prepare_package_draft(source), db,
                                     tmp_path/'backups', confirmed=True,
                                     create_missing_games=True)
    assert (result.created_packages,result.created_games,result.linked_members) == (1,2,2)
    assert [p['name'] for p in read_package_tree(db)] == ['Collection']
    with sqlite3.connect(db) as connection:
        assert {r[0] for r in connection.execute('SELECT title FROM games')} == {'A','B'}
        assert connection.execute('PRAGMA foreign_key_check').fetchall() == []


def test_no_package_rows_means_no_database_mutations(tmp_path):
    source = _source(tmp_path,[
        ['The Dark Spire','DS','Dark Spire, The','','1','Yes','Yes'],
        ['de Blob 2 (DS version)','DS','de Blob 2','','1','Yes','No'],
    ])
    db = _db(tmp_path)
    before = db.read_bytes()
    r = apply_approved_packages(prepare_package_draft(source),db,
                                tmp_path/'backups',confirmed=True,create_missing_games=True)
    assert r.created_packages == 0 and r.backup_path is None
    assert db.read_bytes() == before


def test_singleton_similar_to_multigame_collection_remains_separate(tmp_path):
    source=_source(tmp_path,[
        ['Genuine Bundle','PS4','','A | B','2','No','No'],
        ['A', 'GBA', 'Another Name', 'A','1','No','No'],
    ])
    rep=analyze_csv(source)
    assert len(rep.proposals)==1
    assert rep.proposals[0].name=='Genuine Bundle'
    assert rep.standalone_releases[0].release_label=='Another Name'


def test_inverted_title_preserves_source_provenance(tmp_path):
    source=_source(tmp_path,[['The Alliance Alive','3DS','Alliance Alive, The',
                              'The Alliance Alive','1','Yes','Yes']])
    rel=analyze_csv(source).standalone_releases[0]
    assert rel.original_title==rel.display_title=='The Alliance Alive'
    assert rel.release_label=='Alliance Alive, The'


def test_normalization_does_not_cross_console_for_specific_suffix(tmp_path):
    source=_source(tmp_path,[
        ['de Blob 2 (DS version)','PS3','de Blob 2','','1','Yes','No']
    ])
    assert analyze_csv(source).standalone_releases[0].display_title == 'de Blob 2 (DS version)'
