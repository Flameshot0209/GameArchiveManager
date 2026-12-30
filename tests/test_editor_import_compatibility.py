"""Editor/import identity regressions: public services and disposable data only."""
from contextlib import closing
from pathlib import Path
import csv
import sqlite3

import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from game_archive_manager.library.grid_adapter import LibraryGridAdapter
from game_archive_manager.library.auto_review import classify_import, existing_versions_from_grid
from game_archive_manager.library.import_execution import ImportExecutionDraft
from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.transactional_import import ImportDecision, execute_approved_import
from game_archive_manager.library.package_intelligence import HEADINGS
from game_archive_manager.library.package_import_coordinator import execute_package_aware_import
from game_archive_manager.library.package_database import apply_approved_packages, prepare_package_draft
from game_archive_manager.library.title_aliases import alias_snapshot, read_aliases, source_game_ids


@pytest.fixture
def library(tmp_path):
    database = tmp_path/'library.sqlite3'
    core = LibraryDatabase(database)
    core.initialize()
    PhysicalCollection(database).initialize()
    DigitalArchive(database).initialize()
    return database,core


def csv_source(path, rows, headers=('Game Title','Platform','Downloaded / Archived')):
    with path.open('w',newline='',encoding='utf-8') as stream:
        writer=csv.writer(stream)
        writer.writerow(headers)
        writer.writerows(rows)
    return path


def package_source(root, repeated=False):
    rows = [('Alpha','PS3','Pair','','1','Yes','Yes'),('Beta','PS3','Pair','','1','Yes','No')] if repeated else [
        ('Collection','PS3','','Alpha | Beta','2','Yes','Yes')]
    source=csv_source(root/'packages.csv',rows,HEADINGS)
    decisions=(ImportDecision(2,'create_game'),ImportDecision(3,'create_game')) if repeated else (ImportDecision(2,'skip'),)
    return source,prepare_import(source),decisions


def package_import(database, plan, decisions, development_mode=True):
    return execute_package_aware_import(plan,decisions,database_path=database,
        backup_directory=database.parent/'import_backups',confirmed=True,approve_packages=True,
        development_mode=development_mode)


def editor(database):
    return LibraryTitleEditor(database,database.parent/'editor_backups',development_mode=True)


def rows(database,table):
    with closing(sqlite3.connect(database)) as db:
        return db.execute(f'SELECT * FROM "{table}" ORDER BY rowid').fetchall()


def game(core,title):
    return next(g for g in core.list_games() if g['title']==title)


@pytest.mark.parametrize('repeated',[False,True])
@pytest.mark.parametrize('remember',[False,True])
def test_bound_package_reimport_after_rename_is_idempotent(library,tmp_path,repeated,remember):
    database,core=library
    source,plan,decisions=package_source(tmp_path,repeated)
    original_source=source.read_bytes()
    first=package_import(database,plan,decisions)
    immutable={t:rows(database,t) for t in ('game_versions','archive_packages','archive_package_members',
               'gam_package_source_bindings','spreadsheet_import_rows','digital_records','digital_events')}
    backup=Path(first.games.backup_path).read_bytes()
    editor(database).rename_game(game(core,'Alpha')['id'],'Curated Alpha',confirmed=True,
                                 remember_old_title=remember)
    before=database.read_bytes()
    result=package_import(database,plan,decisions)
    assert result.previously_imported_packages==1
    assert result.games.backup_path is None
    assert database.read_bytes()==before
    assert source.read_bytes()==original_source
    assert Path(first.games.backup_path).read_bytes()==backup
    assert all(rows(database,t)==saved for t,saved in immutable.items())


def test_legacy_package_reimport_uses_unique_reviewed_old_title_alias(library,tmp_path):
    database,core=library
    _,plan,decisions=package_source(tmp_path)
    package_import(database,plan,decisions,development_mode=False)
    editor(database).rename_game(game(core,'Alpha')['id'],'Curated Alpha',confirmed=True)
    before=database.read_bytes()
    result=package_import(database,plan,decisions,development_mode=False)
    assert result.games.backup_path is None and result.previously_imported_packages==1
    assert database.read_bytes()==before


def test_legacy_without_alias_rename_requires_review_before_backup(library,tmp_path):
    database,core=library
    _,plan,decisions=package_source(tmp_path)
    package_import(database,plan,decisions,development_mode=False)
    service=editor(database)
    before=database.read_bytes()
    with pytest.raises(ValueError,match='alias|binding|package'):
        service.rename_game(game(core,'Alpha')['id'],'Curated Alpha',confirmed=True,remember_old_title=False)
    assert database.read_bytes()==before and not service.backup_path.exists()


@pytest.mark.parametrize('remember',[False,True])
def test_standalone_package_reimport_after_rename(library,tmp_path,remember):
    database,core=library
    source,_,_=package_source(tmp_path)
    draft=prepare_package_draft(source)
    first=apply_approved_packages(draft,database,tmp_path/'import_backups',confirmed=True,
                                  create_missing_games=True,development_mode=True)
    saved=rows(database,'archive_package_members')
    original_backup=Path(first.backup_path).read_bytes()
    editor(database).rename_game(game(core,'Alpha')['id'],'Curated Alpha',confirmed=True,
                                 remember_old_title=remember)
    result=apply_approved_packages(draft,database,tmp_path/'import_backups',confirmed=True,
                                   development_mode=True)
    assert result.backup_path is None and result.already_imported==1
    assert rows(database,'archive_package_members')==saved
    assert Path(first.backup_path).read_bytes()==original_backup


def test_binding_detects_replaced_member_even_with_same_title_and_console(library,tmp_path):
    database,core=library
    _,plan,decisions=package_source(tmp_path)
    first=package_import(database,plan,decisions)
    replacement=core.create_game('Alpha','PS3')
    version=core.list_versions(replacement)[0]['id']
    with closing(sqlite3.connect(database)) as db,db:
        old=db.execute('SELECT pm.version_id FROM archive_package_members pm JOIN game_versions v '
                       'ON v.id=pm.version_id JOIN games g ON g.id=v.game_id WHERE g.title=? AND g.id<>?',
                       ('Alpha',replacement)).fetchone()[0]
        db.execute('UPDATE archive_package_members SET version_id=? WHERE version_id=?',(version,old))
    before=database.read_bytes()
    backup=Path(first.games.backup_path).read_bytes()
    with pytest.raises(ValueError,match='membership'):
        package_import(database,plan,decisions)
    assert database.read_bytes()==before
    assert Path(first.games.backup_path).read_bytes()==backup


@pytest.mark.parametrize('statement',[
    "UPDATE gam_package_source_bindings SET source_title='Changed'",
    'DELETE FROM gam_package_source_bindings',
])
def test_saved_source_bindings_are_immutable(library,tmp_path,statement):
    database,_=library
    _,plan,decisions=package_source(tmp_path)
    package_import(database,plan,decisions)
    saved=rows(database,'gam_package_source_bindings')
    with closing(sqlite3.connect(database)) as db:
        with pytest.raises(sqlite3.IntegrityError,match='immutable'):
            db.execute(statement)
        db.rollback()
    assert rows(database,'gam_package_source_bindings')==saved


def test_partial_binding_extension_is_refused_before_backup(library,tmp_path):
    database,_=library
    _,plan,decisions=package_source(tmp_path)
    first=package_import(database,plan,decisions)
    with closing(sqlite3.connect(database)) as db,db:
        db.execute('DROP TRIGGER gam_package_binding_no_update')
    backup=Path(first.games.backup_path).read_bytes()
    before=database.read_bytes()
    with pytest.raises(ValueError,match='extension'):
        package_import(database,plan,decisions)
    assert database.read_bytes()==before
    assert Path(first.games.backup_path).read_bytes()==backup


def test_default_package_api_does_not_create_development_extension(library,tmp_path):
    database,_=library
    _,plan,decisions=package_source(tmp_path)
    package_import(database,plan,decisions,development_mode=False)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'gam_package_%'").fetchall()==[]
        assert db.execute('PRAGMA user_version').fetchone()==(1,)


def test_source_binding_helper_refuses_autocommit_schema_writes(library,tmp_path):
    from game_archive_manager.library.package_source_bindings import save_source_binding
    database,_=library
    source,_,_=package_source(tmp_path)
    draft=prepare_package_draft(source)
    member=draft.report.proposals[0].members[0]
    with closing(sqlite3.connect(database,isolation_level=None)) as db:
        with pytest.raises(RuntimeError,match='transaction'):
            save_source_binding(db,package_id='not-yet-created',version_id='not-yet-created',
                                source_sha256=draft.source_sha256,worksheet=source.stem,
                                member=member,development_mode=True)
        assert db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'gam_package_%'").fetchall()==[]


def test_binding_write_failure_rolls_back_games_members_and_extension(library,tmp_path,monkeypatch):
    database,_=library
    _,plan,decisions=package_source(tmp_path)
    import game_archive_manager.library.package_import_coordinator as coordinator
    real=coordinator.save_source_binding
    def fail(*args,**kwargs):
        real(*args,**kwargs)
        raise RuntimeError('deliberate binding failure')
    monkeypatch.setattr(coordinator,'save_source_binding',fail)
    before=database.read_bytes()
    with pytest.raises(RuntimeError,match='deliberate binding failure'):
        package_import(database,plan,decisions)
    assert database.read_bytes()==before
    with closing(sqlite3.connect(database)) as db:
        assert db.execute('SELECT count(*) FROM games').fetchone()==(0,)
        assert db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'gam_package_%'").fetchall()==[]


def alias_library(database,core,*,scope='PS3'):
    gid=core.create_game('Curated Title','PS3')
    editor(database).add_source_alias(gid,'Original Title',platform=scope,confirmed=True)
    return gid,core.list_versions(gid)[0]['id']


def source_plan(tmp_path,title='Original Title',platform='PS3',**kwargs):
    return prepare_import(csv_source(tmp_path/'incoming.csv',[(title,platform,'No')]),**kwargs)


def test_scoped_alias_snapshot_holds_review_and_matches_console_qualified_title(library,tmp_path):
    database,core=library
    gid,_=alias_library(database,core)
    with closing(sqlite3.connect(database)) as db:
        aliases=alias_snapshot(db)
    versions=existing_versions_from_grid(LibraryGridAdapter(database).load())
    plan=source_plan(tmp_path,title='Original Title (PS3 version)',existing_versions=versions,existing_aliases=aliases)
    assert plan.rows[0].candidate_game_ids==(gid,)
    assert plan.rows[0].resolution=='requires_review'
    report=classify_import(plan,existing_versions=versions,existing_aliases=aliases)
    assert report.safe_new_rows==()
    draft=ImportExecutionDraft(plan,database_path=database,backup_directory=tmp_path/'imports')
    with pytest.raises(ValueError,match='duplicate'):
        draft.create_new(2)


def test_scoped_alias_does_not_block_unrelated_console(library,tmp_path):
    database,core=library
    alias_library(database,core,scope='PS3')
    plan=source_plan(tmp_path,platform='PS2')
    result=execute_approved_import(plan,[ImportDecision(2,'create_game')],database_path=database,
                                   backup_directory=tmp_path/'imports')
    assert result.created_games==1 and len(core.list_games())==2


def test_late_alias_collision_rechecked_inside_final_transaction(library,tmp_path):
    database,core=library
    gid=core.create_game('Curated Title','PS3')
    plan=source_plan(tmp_path)
    assert plan.rows[0].resolution=='proposed_new'
    editor(database).add_source_alias(gid,'Original Title',platform='PS3',confirmed=True)
    before=database.read_bytes()
    with pytest.raises(ValueError,match='source alias'):
        execute_approved_import(plan,[ImportDecision(2,'create_game')],database_path=database,
                                backup_directory=tmp_path/'imports')
    assert database.read_bytes()==before and not (tmp_path/'imports').exists()


def test_alias_collision_keeps_explicit_duplicate_override(library,tmp_path):
    database,core=library
    alias_library(database,core)
    plan=source_plan(tmp_path)
    result=execute_approved_import(plan,[ImportDecision(2,'create_game',allow_duplicate=True)],
                                   database_path=database,backup_directory=tmp_path/'imports')
    assert result.created_games==1 and len(core.list_games())==2


def test_ambiguous_alias_and_canonical_owner_retained_for_manual_selection(library,tmp_path):
    database,core=library
    gid,vid=alias_library(database,core)
    other=core.create_game('Original Title','PS3')
    with closing(sqlite3.connect(database)) as db:
        assert source_game_ids(db,'Original Title','PS3')=={gid,other}
        aliases=alias_snapshot(db)
    versions=existing_versions_from_grid(LibraryGridAdapter(database).load())
    plan=source_plan(tmp_path,existing_versions=versions,existing_aliases=aliases)
    assert set(plan.rows[0].candidate_game_ids)=={gid,other}
    assert classify_import(plan,existing_versions=versions,existing_aliases=aliases).safe_new_rows==()
    result=execute_approved_import(plan,[ImportDecision(2,'use_version',version_id=vid)],
                                   database_path=database,backup_directory=tmp_path/'imports')
    assert result.matched_versions==1 and result.created_games==0
    assert len(core.list_games())==2


def test_changed_source_alias_reimport_reuses_selected_version_and_preserves_raw_provenance(library,tmp_path):
    database,core=library
    original=csv_source(tmp_path/'first.csv',[('Original Title','PS3','No')])
    original_bytes=original.read_bytes()
    first=prepare_import(original)
    execute_approved_import(first,[ImportDecision(2,'create_game')],database_path=database,
                            backup_directory=tmp_path/'imports')
    gid=game(core,'Original Title')['id']
    vid=core.list_versions(gid)[0]['id']
    saved=rows(database,'spreadsheet_import_rows')
    editor(database).rename_game(gid,'Curated Title',confirmed=True)
    later=csv_source(tmp_path/'later.csv',[('Original Title','PS3','No'),('Unrelated Game','PS2','No')])
    plan=prepare_import(later)
    execute_approved_import(plan,[ImportDecision(2,'use_version',version_id=vid),ImportDecision(3,'create_game')],
                            database_path=database,backup_directory=tmp_path/'imports')
    assert len(core.list_games())==2
    assert rows(database,'spreadsheet_import_rows')[:1]==saved
    assert original.read_bytes()==original_bytes


def test_global_alias_carries_trusted_logical_title_across_owner_consoles(library,tmp_path):
    database,core=library
    gid=core.create_game('Example (PS2 version)','PS2')
    core.add_version(gid,'PS3')
    editor(database).rename_game(gid,'Curated Name',confirmed=True)
    with closing(sqlite3.connect(database)) as db:
        assert source_game_ids(db,'Example','PS3')=={gid}
        aliases=alias_snapshot(db)
    versions=existing_versions_from_grid(LibraryGridAdapter(database).load())
    plan=source_plan(tmp_path,title='Example',platform='PS3',existing_versions=versions,existing_aliases=aliases)
    assert plan.rows[0].candidate_game_ids==(gid,)
    assert classify_import(plan,existing_versions=versions,existing_aliases=aliases).safe_new_rows==()
    draft=ImportExecutionDraft(plan,database_path=database,backup_directory=tmp_path/'imports')
    with pytest.raises(ValueError,match='duplicate'):
        draft.create_new(2)
    with pytest.raises(ValueError,match='alias'):
        execute_approved_import(plan,[ImportDecision(2,'create_game')],database_path=database,
                                backup_directory=tmp_path/'imports')
    assert len(core.list_games())==1


def test_foreign_alias_table_is_refused_before_import_backup(library,tmp_path):
    database,_=library
    with closing(sqlite3.connect(database)) as db,db:
        db.execute('CREATE TABLE game_title_aliases(id TEXT PRIMARY KEY,game_id TEXT,source_title TEXT,platform TEXT,created_at TEXT)')
    plan=source_plan(tmp_path)
    before=database.read_bytes()
    with pytest.raises(ValueError,match='alias table'):
        execute_approved_import(plan,[ImportDecision(2,'create_game')],database_path=database,
                                backup_directory=tmp_path/'imports')
    assert database.read_bytes()==before and not (tmp_path/'imports').exists()


def test_alias_reader_distinguishes_missing_from_ambiguous(library):
    database,core=library
    first=core.create_game('First','PS3')
    second=core.create_game('Second','PS3')
    service=editor(database)
    service.add_source_alias(first,'Édition',platform='PS3',confirmed=True)
    # Historical SQLite NOCASE is ASCII-only; an externally supplied legacy
    # Unicode alias can be ambiguous under the shared Python identity rule.
    with closing(sqlite3.connect(database)) as db,db:
        db.execute("INSERT INTO game_title_aliases VALUES ('legacy',?,'édition','PS3','historical')",(second,))
    with closing(sqlite3.connect(database)) as db:
        assert len(read_aliases(db))==2
        assert source_game_ids(db,'ÉDITION','PS3')=={first,second}
        assert source_game_ids(db,'Missing','PS3')==set()


def test_import_ui_never_auto_approves_alias_from_unannotated_plan(library,tmp_path):
    from PySide6.QtWidgets import QApplication
    from game_archive_manager.library.import_workflow_view import ExecutableImportReviewPanel
    app=QApplication.instance() or QApplication([])
    database,core=library
    alias_library(database,core)
    plan=source_plan(tmp_path)
    panel=ExecutableImportReviewPanel(database,tmp_path/'imports')
    try:
        panel.set_plan(plan)
        report=panel.auto_review_ui.scan()
        assert report is not None and report.safe_new_rows==()
        assert panel.draft.decision_for(2) is None
        assert not (tmp_path/'imports').exists()
    finally:
        panel.close()
