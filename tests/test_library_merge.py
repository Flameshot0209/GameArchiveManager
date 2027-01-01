from pathlib import Path
import sqlite3
from contextlib import closing
import pytest

from game_archive_manager.core import library_sync as sync
from game_archive_manager.core.library_clone import install_with_portable_clone
from game_archive_manager.core.library_merge import MergeConflict
from game_archive_manager.core.library_sync_baseline import logical_state
from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.core.portable_bootstrap import inventory, package_use_lock
from game_archive_manager.application_startup import initialize_library, open_session
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.application_title_storage import ApplicationTitleStorage, read_editor_receipt
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from test_library_clone import parents
from test_library_sync import paired, Interrupted
from test_local_artwork_cache import qapp, image_bytes


def editions(tmp_path, mode="standard"):
    _, dst, source = parents(tmp_path, mode)
    other = "portable" if mode == "standard" else "standard"
    target = getattr(ApplicationLayout, other)(dst, create=True)
    initialize_library(target)
    return source, target


def game(layout, title, platform):
    db = LibraryDatabase(layout.library_database())
    gid = db.create_game(title, platform)
    return gid, db.list_versions(gid)[0]["id"]


def retrieve(source,target,**kwargs):
    return sync.pull_library(source.root.parent,source.mode,target.root.parent,target.mode,
                             confirmed=True,merge=True,**kwargs)


def titles(layout):
    with closing(sqlite3.connect(layout.library_database())) as db, db:
        return {r[0] for r in db.execute("SELECT title FROM games")}


def cover(session,vid,color):
    games=session.adapter.load()
    plan=session.cache.preview_assignment(games,vid,image_bytes(color),source_label="fixture.png")
    session.cache.assign(games,plan,confirmed=True,front_cover_confirmed=True,rights_confirmed=True)


@pytest.mark.parametrize("mode",["standard","portable"])
def test_independent_additive_merge_with_art_and_queue(tmp_path,qapp,mode):
    source,target=editions(tmp_path,mode)
    sg,sv=game(source,"Shared game","GBA")
    tg,tv=game(target,"Shared game","GBA")
    assert (sg,sv)!=(tg,tv)
    extra=LibraryDatabase(source.library_database()).add_version(sg,"DS")
    _,source_only=game(source,"Source game","PS2")
    _,local=game(target,"Local game","PS3")
    with open_session(source) as session:
        cover(session,sv,"red")
        session.pipeline.enqueue(source_only,{"fixture":True})
    with open_session(target) as session:
        cover(session,local,"blue")
        session.pipeline.enqueue(local,{"fixture":True})
    queue=target.queue_database().read_bytes()
    before=inventory(source.root)
    assert retrieve(source,target)[0]=="merged"
    assert inventory(source.root)==before
    assert titles(target)=={"Shared game","Source game","Local game"}
    versions=LibraryDatabase(target.library_database()).list_versions(tg)
    assert {r["platform"] for r in versions}=={"GBA","DS"}
    assert any(r["id"]==tv and r["is_preferred"] for r in versions)
    assert target.queue_database().read_bytes()==queue
    with open_session(target) as session:
        assert len(session.pipeline.jobs())==1
        assert {tv,local}<=set(session.cache.load(session.adapter.load()).images)
    result=logical_state(target)
    retrieve(source,target)
    assert logical_state(target)==result


def test_install_merges_existing_and_conflict_does_not_install(tmp_path):
    source,target=editions(tmp_path,"portable")
    game(source,"Source","DS")
    game(target,"Target","PS2")
    package=tmp_path/"package"
    package.mkdir()
    installed=tmp_path/"installed"
    called=[]
    result=install_with_portable_clone(source.root.parent,target.root.parent,package,installed,
                                       lambda:called.append(True))
    assert result==target and called==[True] and titles(target)=={"Source","Target"}
    with closing(sqlite3.connect(source.library_database())) as db, db:
        db.execute("UPDATE games SET title='Different title'")
    old=inventory(target.root)
    with pytest.raises(MergeConflict,match="Different saved title"):
        install_with_portable_clone(source.root.parent,target.root.parent,package,installed,
                                    lambda:pytest.fail("conflict must not install"))
    assert inventory(target.root)==old


@pytest.mark.parametrize("boundary",range(1,7))
def test_diverged_merge_publication_recovers(tmp_path,monkeypatch,boundary):
    source,target,_,_=paired(tmp_path)
    game(source,"Source game","GBA")
    game(target,"Target game","DS")
    before=inventory(source.root)
    old=logical_state(target)
    original=sync._move
    calls=[]
    def interrupt(a,b):
        original(a,b)
        calls.append((a,b))
        if len(calls)==boundary:
            raise Interrupted
    with monkeypatch.context() as patch:
        patch.setattr(sync,"_move",interrupt)
        with pytest.raises(Interrupted):
            retrieve(source,target)
    with package_use_lock(target.root.parent,state=True):
        assert sync.recover_pending_sync(target.root.parent,target.mode)==(boundary<6)
    assert inventory(source.root)==before
    if boundary<6:
        assert logical_state(target)==old
    else:
        assert titles(target)=={"Original","Source game","Target game"}
    assert not sync.recover_pending_sync(target.root.parent,target.mode)


def test_conflicting_cover_preserves_both(tmp_path,qapp):
    source,target,_,vid=paired(tmp_path)
    for layout,color in ((source,"red"),(target,"blue")):
        with open_session(layout) as session:
            cover(session,vid,color)
    before=inventory(source.root),inventory(target.root)
    with pytest.raises(MergeConflict,match="assignments"):
        retrieve(source,target)
    assert (inventory(source.root),inventory(target.root))==before


def test_local_and_source_editor_backups_survive(tmp_path,qapp):
    source,target,_,_=paired(tmp_path)
    for layout,name in ((source,"Source"),(target,"Target")):
        gid,_=game(layout,name,"DS")
        with open_session(layout) as session:
            store=ApplicationTitleStorage(layout,session=session,resume=True)
            store.create_session_baseline()
            editor=LibraryTitleEditor(store.database,store.backups,development_mode=True,storage_context=store)
            assert editor.rename_game(gid,name+" changed",confirmed=True).changed
    left,_=read_editor_receipt(source)
    right,_=read_editor_receipt(target)
    retrieve(source,target)
    merged,_=read_editor_receipt(target)
    assert merged["operations"]==dict(right["operations"],**left["operations"])
    assert merged["baseline"]==right["baseline"]
    assert titles(target)=={"Original","Source changed","Target changed"}


def test_imported_duplicate_source_rows_and_collections(tmp_path):
    from test_transactional_import import source as csv_source, get_imports
    from game_archive_manager.library.user_collections import create_schema
    from uuid import uuid4
    source,target=editions(tmp_path)
    common=csv_source(tmp_path,[["Yes","Imported game","GBA","","",""]])
    for layout in (source,target):
        backup=layout.directory("library")/("import-backup-"+uuid4().hex)
        # Existing import fixture uses a "backup" child; use the real importer
        # directly with the application-recognized recovery directory.
        from game_archive_manager.library.import_mapping import prepare_import
        from game_archive_manager.library.transactional_import import execute_approved_import, ImportDecision
        plan=prepare_import(common)
        execute_approved_import(plan,[ImportDecision(row.source_row,"create_game") for row in plan.rows],
                                database_path=layout.library_database(),backup_directory=backup)
    sg=LibraryDatabase(source.library_database()).list_games()[0]["id"]
    tg=LibraryDatabase(target.library_database()).list_games()[0]["id"]
    new,_=game(source,"Another collection game","DS")
    for layout,members in ((source,[sg,new]),(target,[tg])):
        with closing(sqlite3.connect(layout.library_database())) as db, db:
            db.execute("BEGIN IMMEDIATE")
            create_schema(db)
            cid=uuid4().hex
            db.execute("INSERT INTO gam_user_collections VALUES (?, 'Series', 'series')",(cid,))
            db.executemany("INSERT INTO gam_user_collection_members VALUES (?,?)",[(cid,g) for g in members])
    assert retrieve(source,target)[0]=="merged"
    assert get_imports(target.library_database())==1
    with closing(sqlite3.connect(target.library_database())) as db, db:
        assert db.execute("SELECT COUNT(*) FROM digital_records").fetchone()==(1,)
        assert db.execute("SELECT COUNT(*) FROM gam_user_collections").fetchone()==(1,)
        assert {r[0] for r in db.execute("SELECT game_id FROM gam_user_collection_members")}=={tg,new}
        assert db.execute("SELECT game_id FROM spreadsheet_import_rows").fetchone()==(tg,)
    state=logical_state(target)
    retrieve(source,target)
    assert logical_state(target)==state


def test_existing_pending_artwork_accepts_verified_additive_cover(tmp_path,qapp):
    source,target,_,vid=paired(tmp_path)
    with open_session(target) as session:
        assert session.artwork_pipeline.enqueue_artwork([vid])==1
    with open_session(source) as session:
        cover(session,vid,"red")
    before=target.directory("queues")/"artwork.sqlite3"
    evidence=before.read_bytes()
    assert retrieve(source,target)[0]=="merged"
    assert before.read_bytes()==evidence
    with open_session(target) as session:
        job=session.artwork_pipeline.jobs()[0]
        assert session.artwork(job)["status"]=="already_assigned"


def test_independent_bound_package_preserves_original_provenance(tmp_path):
    from test_editor_import_compatibility import package_source, rows
    from game_archive_manager.library.package_import_coordinator import execute_package_aware_import
    from uuid import uuid4
    source,target=editions(tmp_path)
    _,plan,decisions=package_source(tmp_path,repeated=True)
    for layout in (source,target):
        backup=layout.directory("library")/("import-backup-"+uuid4().hex)
        execute_package_aware_import(plan,decisions,database_path=layout.library_database(),
            backup_directory=backup,confirmed=True,approve_packages=True,development_mode=True)
    stable=("archive_packages","archive_package_members","gam_package_source_bindings","spreadsheet_import_rows")
    saved={t:rows(target.library_database(),t) for t in stable}
    game(source,"Exclusive","GBA")
    assert retrieve(source,target)[0]=="merged"
    assert all(rows(target.library_database(),t)==saved[t] for t in stable)
    assert titles(target)=={"Alpha","Beta","Exclusive"}
    assert retrieve(source,target)==("same",None)


def test_relocated_portable_retrieves_then_uninstall_verifies_v2_history(tmp_path):
    source,target,_,_=paired(tmp_path,"portable")
    game(source,"Portable exclusive","GBA")
    game(target,"Standard exclusive","DS")
    relocated=tmp_path/"relocated GAM"
    source.root.parent.rename(relocated)
    source=ApplicationLayout.portable(relocated)
    assert retrieve(source,target)[0]=="merged"
    assert titles(target)=={"Original","Portable exclusive","Standard exclusive"}
    from game_archive_manager.core.standard_data_removal import _plan
    files,_=_plan(target)
    assert any(name.startswith("sync-history/") and name.endswith("master.sqlite3") for name in files)
    # The verified retained snapshot is recognized by the detached uninstaller.
    from test_standard_data_removal import detached_data_removal
    detached_data_removal(tmp_path,target.root.parent)
    assert not target.root.exists() and source.root.exists()
