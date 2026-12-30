from __future__ import annotations

from contextlib import closing
import sqlite3
import pytest
from game_archive_manager.library.editor_rename import LibraryTitleEditor


@pytest.fixture
def editor(tmp_path):
    path = tmp_path / 'library.sqlite3'
    with closing(sqlite3.connect(path)) as db:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('PRAGMA user_version=1')
        db.executescript('''CREATE TABLE games (id TEXT PRIMARY KEY, title TEXT NOT NULL);
            CREATE TABLE game_versions (id TEXT PRIMARY KEY, game_id TEXT NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
              platform TEXT NOT NULL, edition TEXT NOT NULL DEFAULT '', is_preferred INTEGER DEFAULT 0);
            CREATE TABLE digital_records(version_id TEXT PRIMARY KEY REFERENCES game_versions(id), origin TEXT);
            CREATE TABLE physical_copies(version_id TEXT REFERENCES game_versions(id), owner TEXT, quantity INT);
            CREATE TABLE archive_packages (id TEXT PRIMARY KEY,package_name TEXT);
            CREATE TABLE archive_package_members(package_id TEXT REFERENCES archive_packages(id),
              version_id TEXT REFERENCES game_versions(id),source_row INT,original_status TEXT);
            INSERT INTO games VALUES ('g1','Sonic Colors'),('g2','LittleBigPlanet 3');
            INSERT INTO game_versions VALUES ('v1','g1','DS','',1),('v2','g1','Wii','',0),('v3','g2','PS3','',1);
            INSERT INTO digital_records VALUES ('v1','imported');
            INSERT INTO physical_copies VALUES ('v2','Player',2);
            INSERT INTO archive_packages VALUES ('p1','Some Collection');
            INSERT INTO archive_package_members VALUES ('p1','v2',5,'No');
        ''')
        db.commit()
    return LibraryTitleEditor(path, tmp_path / 'backups', development_mode=True)


def test_preview_read_only(editor):
    p=editor.preview_rename('g1','Sonic Colours')
    assert (p.old_title,p.new_title,p.version_count)==('Sonic Colors','Sonic Colours',2)
    assert p.previous_title_will_be_alias
    assert not editor.backup_path.exists()
    with closing(sqlite3.connect(editor.database_path)) as c:
        assert c.execute("SELECT 1 FROM sqlite_master WHERE name='game_title_aliases'").fetchone() is None


def test_rename_rejected_without_confirmation(editor):
    with pytest.raises(PermissionError):editor.rename_game('g1','New')
    assert not editor.backup_path.exists()


def test_rename_preserves_versions_and_archive_relationships(editor):
    r=editor.rename_game('g1','Sonic Colors - Preferred Name',confirmed=True)
    assert r.changed and r.backup_path==str(editor.backup_path)
    with closing(sqlite3.connect(editor.database_path)) as db:
        assert db.execute('SELECT title FROM games WHERE id="g1"').fetchone()[0]=='Sonic Colors - Preferred Name'
        assert db.execute('SELECT COUNT(*) FROM game_versions WHERE game_id="g1"').fetchone()[0]==2
        assert db.execute('SELECT origin FROM digital_records WHERE version_id="v1"').fetchone()==('imported',)
        assert db.execute('SELECT quantity FROM physical_copies WHERE version_id="v2"').fetchone()==(2,)
        assert db.execute('SELECT package_id FROM archive_package_members WHERE version_id="v2"').fetchone()==('p1',)
        assert db.execute('PRAGMA foreign_key_check').fetchall()==[]
    assert editor.match_source_title('Sonic Colors')=='g1'
    assert editor.match_source_title('Sonic Colors - Preferred Name')=='g1'


def test_backup_captures_before_state(editor):
    editor.rename_game('g1','Other Name',confirmed=True)
    with closing(sqlite3.connect(editor.backup_path)) as db:
        assert db.execute('SELECT title FROM games WHERE id="g1"').fetchone()==('Sonic Colors',)
    assert 'pre_edit' in editor.backup_path.name


def test_noop_no_backup(editor):
    assert not editor.rename_game('g1','Sonic Colors',confirmed=True).changed
    assert not editor.backup_path.exists()


def test_rename_can_decline_alias(editor):
    editor.rename_game('g1','Another Name',confirmed=True,remember_old_title=False)
    assert editor.aliases('g1')==()
    assert editor.match_source_title('Sonic Colors') is None


def test_new_title_collision(editor):
    with pytest.raises(ValueError,match='different game'):
        editor.rename_game('g1','littlebigplanet 3',confirmed=True)
    assert not editor.backup_path.exists()


def test_rename_missing_game(editor):
    with pytest.raises(ValueError,match='does not exist'):
        editor.rename_game('none','Hello',confirmed=True)


@pytest.mark.parametrize('name',[None,'',' \n ','a'*401,'\0Invalid'])
def test_rejects_invalid_names(editor,name):
    with pytest.raises(ValueError):editor.preview_rename('g1',name)


def test_stale_confirmation(editor):
    with pytest.raises(ValueError,match='since confirmation'):
        editor.rename_game('g1','New Name',confirmed=True,expected_old_title='Wrong')
    assert not editor.backup_path.exists()


def test_old_name_stored_only_once(editor):
    editor.rename_game('g1','New Name',confirmed=True)
    editor.rename_game('g1','Even Newer',confirmed=True)
    assert editor.aliases('g1')==(('New Name',''),('Sonic Colors',''))
    assert editor.match_source_title('Sonic Colors')=='g1'


def test_explicit_alias_requires_confirmation(editor):
    with pytest.raises(PermissionError):
        editor.add_source_alias('g1','Sonic Colors (DS version)',platform='DS')


def test_scoped_source_alias(editor):
    r=editor.add_source_alias('g1','Sonic Colors (DS version)',platform='DS',confirmed=True)
    assert r.changed
    assert editor.match_source_title('Sonic Colors (DS version)','DS')=='g1'
    assert editor.match_source_title('Sonic Colors (DS version)','Wii') is None
    assert editor.aliases('g1')==(('Sonic Colors (DS version)','DS'),)


def test_alias_idempotent(editor):
    editor.add_source_alias('g1','Sonic Colors (DS version)',platform='DS',confirmed=True)
    second=editor.add_source_alias('g1','Sonic Colors (DS version)',platform='DS',confirmed=True)
    assert not second.changed
    with closing(sqlite3.connect(editor.database_path)) as db:
        assert db.execute('SELECT COUNT(*) FROM game_title_aliases').fetchone()[0]==1


def test_alias_conflict_with_canonical(editor):
    with pytest.raises(ValueError,match='different game'):
        editor.add_source_alias('g1','LittleBigPlanet 3',confirmed=True)


def test_alias_conflict_another_owner(editor):
    editor.add_source_alias('g1','Other Title',confirmed=True)
    with pytest.raises(ValueError,match='another game'):
        editor.add_source_alias('g2','other title',confirmed=True)


def test_distinct_console_alias_owners_allowed(editor):
    editor.add_source_alias('g1','Demo Name',platform='DS',confirmed=True)
    editor.add_source_alias('g2','Demo Name',platform='PS3',confirmed=True)
    assert editor.match_source_title('Demo Name','DS')=='g1'
    assert editor.match_source_title('Demo Name','PS3')=='g2'
    assert editor.match_source_title('Demo Name') is None


def test_global_alias_conflicts_with_scoped_other_owner(editor):
    editor.add_source_alias('g1','Demo Name',platform='DS',confirmed=True)
    with pytest.raises(ValueError):
        editor.add_source_alias('g2','Demo Name',confirmed=True)


def test_corrupt_database_rejected(editor):
    with closing(sqlite3.connect(editor.database_path)) as db:
        db.execute('PRAGMA user_version=99')
    with pytest.raises(ValueError,match='schema v1'):
        editor.games()


def test_missing_database_rejected(tmp_path):
    with pytest.raises(FileNotFoundError):
        LibraryTitleEditor(tmp_path/'missing.sqlite3',tmp_path/'backup').games()


def test_noop_alias_matching_canonical(editor):
    assert not editor.add_source_alias('g1','Sonic Colors',confirmed=True).changed
    assert not editor.backup_path.exists()


def test_title_format_and_unicode(editor):
    x=editor.rename_game('g1','  Pokémon  Édition  ',confirmed=True)
    assert x.current_title=='Pokémon Édition'


def test_old_alias_collision_after_rename(editor):
    editor.rename_game('g1','New Name',confirmed=True)
    with pytest.raises(ValueError):
        editor.rename_game('g2','Sonic Colors',confirmed=True)


def test_preimport_backup_separate(editor):
    original=editor.backup_directory/'master_library.pre_import.sqlite3'
    original.parent.mkdir(parents=True,exist_ok=True)
    original.write_bytes(b'NEVER OVERWRITE')
    editor.rename_game('g1','Different Title',confirmed=True)
    assert original.read_bytes()==b'NEVER OVERWRITE'


def test_rename_preview_counts_without_filesystem_touch(editor):
    assert len(editor.games())==2
    editor.aliases('g1')
    assert not editor.backup_directory.exists()


def test_failed_update_rolls_back_alias_and_title(editor):
    with closing(sqlite3.connect(editor.database_path)) as db:
        db.execute('''CREATE TRIGGER stop_rename BEFORE UPDATE OF title ON games
                      BEGIN SELECT RAISE(FAIL,'deliberate test failure'); END''')
        db.commit()
    with pytest.raises(sqlite3.IntegrityError,match='deliberate'):
        editor.rename_game('g1','Failing Title',confirmed=True)
    with closing(sqlite3.connect(editor.database_path)) as db:
        assert db.execute('SELECT title FROM games WHERE id="g1"').fetchone()==('Sonic Colors',)
        assert db.execute("SELECT name FROM sqlite_master WHERE name='game_title_aliases'").fetchone() is None
    assert editor.backup_path.exists()


def test_failure_of_backup_prevents_write(editor,monkeypatch):
    def failed():raise OSError('simulated disk full')
    monkeypatch.setattr(editor,'_make_backup',failed)
    with pytest.raises(OSError,match='disk full'):
        editor.rename_game('g1','Never Rename',confirmed=True)
    assert editor.games()[1][1]=='Sonic Colors'


def test_ambiguous_canonical_title_has_no_lookup(tmp_path):
    path=tmp_path/'library.sqlite3'
    with closing(sqlite3.connect(path)) as db:
        db.executescript('''PRAGMA user_version=1;
            CREATE TABLE games(id TEXT PRIMARY KEY,title TEXT);
            CREATE TABLE game_versions(id TEXT PRIMARY KEY,game_id TEXT,platform TEXT);
            INSERT INTO games VALUES ('a','Same Name'),('b','same name');''')
        db.commit()
    e=LibraryTitleEditor(path,tmp_path/'backs')
    assert e.match_source_title('SAME NAME') is None
