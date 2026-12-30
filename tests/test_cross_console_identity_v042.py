"""Read-only mapping plus atomic package-aware import of console variants."""
import sqlite3
import pytest
from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.cross_console_identity import (
    logical_title, plan_console_identities, eligible_group_rows)
from game_archive_manager.library.package_import_coordinator import execute_package_aware_import
from game_archive_manager.library.transactional_import import ImportDecision
from test_package_import_coordinator import build, row


def test_console_qualifier_stripping():
    assert logical_title('Sonic Colors (DS version)','DS')=='Sonic Colors'
    assert logical_title('Sonic Colors (Wii version)','Wii')=='Sonic Colors'
    assert logical_title('LittleBigPlanet (PSP)','PSP')=='LittleBigPlanet'
    assert logical_title('Sonic Colors (DS version)','Wii')=='Sonic Colors (DS version)'
    assert logical_title('Persona 5 Royal (PS5)','PS5')=='Persona 5 Royal'
    assert logical_title('Silent Hill 2 Remake','PS5')=='Silent Hill 2 Remake'


def test_master_identity_groups_are_explicit_and_bounded(master_archive_test_csv):
    groups=plan_console_identities(prepare_import(master_archive_test_csv))
    indexed={frozenset(g.source_rows):g for g in groups}
    assert len(groups)==15
    assert indexed[frozenset((1045,1046))].title=='Sonic Colors'
    assert indexed[frozenset((1095,1096))].title=='Star Wars: Episode III - Revenge of the Sith'
    assert indexed[frozenset((1199,1200))].title=='The Lord of the Rings: The Return of the King'
    assert indexed[frozenset((1220,1221))].title=='The Urbz: Sims in the City'
    for disallowed in ((558,560),(604,606),(667,668),(736,1224),(741,1129),
                       (1176,1177),(1176,1178),(808,809),(1020,1021)):
        assert frozenset(disallowed) not in indexed


def test_manual_skip_blocks_whole_group(tmp_path):
    plan,db,_=build(tmp_path,[row('Sonic Colors (DS version)','DS'),
                              row('Sonic Colors (Wii version)','Wii')])
    groups=plan_console_identities(plan)
    assert len(groups)==1
    assert eligible_group_rows(groups,plan,decisions={2:ImportDecision(2,'skip'),3:None})==()
    assert eligible_group_rows(groups,plan,decisions={2:ImportDecision(2,'create_game'),3:None})==(3,)


def test_existing_title_blocks_auto_group(tmp_path):
    plan,db,_=build(tmp_path,[row('Sonic Colors (DS version)','DS'),
                              row('Sonic Colors (Wii version)','Wii')])
    assert not plan_console_identities(plan,existing_games=[{'title':'Sonic Colors'}])


def test_same_console_not_grouped(tmp_path):
    plan,db,_=build(tmp_path,[row('Sonic Colors (DS version)','DS'),row('Sonic Colors','DS')])
    assert not plan_console_identities(plan)


def test_one_logical_game_multiple_console_versions_atomic(tmp_path):
    plan,db,_=build(tmp_path,[row('Bundle','PS4',covered='Alpha | Beta',count='2'),
                              row('Sonic Colors (DS version)','DS',status='Yes'),
                              row('Sonic Colors (Wii version)','Wii')])
    d=[ImportDecision(2,'skip'),ImportDecision(3,'create_game'),ImportDecision(4,'create_game')]
    out=execute_package_aware_import(plan,d,database_path=db,backup_directory=tmp_path/'backups',
                                     confirmed=True,approve_packages=True)
    with sqlite3.connect(db) as c:
        games=c.execute('SELECT title FROM games ORDER BY title').fetchall()
        assert games==[('Alpha',),('Beta',),('Sonic Colors',)]
        vids=c.execute('SELECT v.platform,v.game_id,v.is_preferred FROM game_versions v JOIN games g ON g.id=v.game_id WHERE g.title="Sonic Colors" ORDER BY platform').fetchall()
        assert len(vids)==2 and {x[0] for x in vids}=={'DS','Wii'}
        assert len({x[1] for x in vids})==1 and sum(x[2] for x in vids)==1
        source_ids=c.execute('SELECT game_id FROM spreadsheet_import_rows WHERE source_row IN (3,4)').fetchall()
        assert len({r[0] for r in source_ids})==1
        assert c.execute("SELECT COUNT(*) FROM digital_records WHERE origin='imported'").fetchone()[0]==1
        assert c.execute('PRAGMA foreign_key_check').fetchone() is None
    assert out.games.backup_path
    repeated=execute_package_aware_import(plan,d,database_path=db,backup_directory=tmp_path/'backups',
                                          confirmed=True,approve_packages=True)
    assert repeated.games.backup_path is None
    with sqlite3.connect(db) as c:
        assert c.execute('SELECT COUNT(*) FROM games').fetchone()[0]==3
        assert c.execute('SELECT COUNT(*) FROM game_versions').fetchone()[0]==4


def test_partial_decisions_do_not_autoconsolidate(tmp_path):
    plan,db,_=build(tmp_path,[row('Bundle','PS4',covered='Alpha | Beta',count='2'),
                              row('Sonic Colors (DS version)','DS'),
                              row('Sonic Colors (Wii version)','Wii')])
    d=[ImportDecision(2,'skip'),ImportDecision(3,'create_game'),ImportDecision(4,'skip')]
    execute_package_aware_import(plan,d,database_path=db,backup_directory=tmp_path/'backups',
                                 confirmed=True,approve_packages=True)
    with sqlite3.connect(db) as c:
        assert c.execute('SELECT count(*) FROM games WHERE title="Sonic Colors"').fetchone()[0]==0
        assert c.execute('SELECT count(*) FROM games WHERE title="Sonic Colors (DS version)"').fetchone()[0]==1


def test_existing_canonical_collision_rolls_back(tmp_path):
    plan,db,_=build(tmp_path,[row('Bundle','PS4',covered='Alpha | Beta',count='2'),
                              row('Sonic Colors (DS version)','DS'),
                              row('Sonic Colors (Wii version)','Wii')])
    with sqlite3.connect(db) as c:
        c.execute("INSERT INTO games (id,title) VALUES ('collision','Sonic Colors')")
        c.execute("INSERT INTO game_versions (id,game_id,platform,is_preferred) VALUES ('collision-v','collision','PS2',1)")
    d=[ImportDecision(2,'skip'),ImportDecision(3,'create_game'),ImportDecision(4,'create_game')]
    with pytest.raises(ValueError,match='already has'):
        execute_package_aware_import(plan,d,database_path=db,backup_directory=tmp_path/'backups',
                                     confirmed=True,approve_packages=True)
    with sqlite3.connect(db) as c:
        assert c.execute('SELECT COUNT(*) FROM games').fetchone()[0]==1
        assert c.execute("SELECT name FROM sqlite_master WHERE name='archive_packages'").fetchone() is None


def test_master_archive_fixture_isolated_read_only_copy(tmp_path):
    from conftest import _copy_master_archive_source
    original = tmp_path / "original.csv"
    original.write_bytes(b"title,console\nExample,DS\n")
    data = original.read_bytes()
    before = original.stat().st_mtime_ns
    isolated = tmp_path / "isolation"
    isolated.mkdir()
    snapshot = _copy_master_archive_source(isolated, str(original))
    assert snapshot.parent == isolated and snapshot != original
    assert snapshot.read_bytes() == data
    snapshot.write_bytes(b"test-only mutation")
    assert original.read_bytes() == data and original.stat().st_mtime_ns == before


@pytest.mark.parametrize("kind", ["relative", "missing", "directory", "empty", "blank"])
def test_master_archive_fixture_explicit_invalid_input_refuses(tmp_path, kind):
    from conftest import _copy_master_archive_source
    if kind == "relative":
        value = "relative.csv"
    elif kind == "missing":
        value = str(tmp_path / "missing.csv")
    elif kind == "directory":
        value = str(tmp_path)
    elif kind == "blank":
        value = ""
    else:
        path = tmp_path / "empty.csv"
        path.touch()
        value = str(path)
    with pytest.raises(ValueError):
        _copy_master_archive_source(tmp_path, value)
    assert not (tmp_path / "Master Archive - All Games.csv").exists()


def test_master_archive_fixture_optional_absence_returns_none(tmp_path):
    from conftest import _copy_master_archive_source
    assert _copy_master_archive_source(tmp_path, None, tmp_path / "not-present.csv") is None
    assert not list(tmp_path.iterdir())
