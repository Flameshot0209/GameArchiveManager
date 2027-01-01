from dataclasses import replace
from pathlib import Path
import sqlite3
import pytest
from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.library.application_title_storage import ApplicationTitleStorage
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.manual_library import preview_manual_edit,execute_manual_edit
from game_archive_manager.library.grid_adapter import LibraryGridAdapter
from game_archive_manager.library.record_deletion import preview_record_deletion,execute_record_deletion
from game_archive_manager.library.record_restoration import preview_record_restoration,execute_record_restoration

@pytest.fixture
def lab(tmp_path):
    layout=ApplicationLayout.standard(tmp_path,create=True)
    db=LibraryDatabase(layout.library_database())
    db.initialize()
    return ApplicationTitleStorage(layout),db

def apply(storage,op,**kwargs):
    return execute_manual_edit(storage,preview_manual_edit(storage,op,**kwargs),confirmed=True)

def test_add_preference_collection_and_backups(lab):
    storage,db=lab
    created=apply(storage,"create_game",title="Manual Puzzle",platform="PlayStation 2")
    assert db.list_games()[0]["id"]==created.game_id
    assert db.list_versions(created.game_id)[0]["platform"]=="PS2"
    with pytest.raises(ValueError,match="already exists"):
        preview_manual_edit(storage,"create_game",title="manual puzzle",platform="PS3")
    with pytest.raises(ValueError,match="already exists"):
        preview_manual_edit(storage,"add_version",game_id=created.game_id,platform="PS 2")
    second=apply(storage,"add_version",game_id=created.game_id,platform="PS3")
    preferred=apply(storage,"set_preferred",game_id=created.game_id,version_id=second.version_id)
    assert preferred.changed
    assert next(v for v in db.list_versions(created.game_id) if v["is_preferred"])["id"]==second.version_id
    assert not apply(storage,"set_preferred",game_id=created.game_id,version_id=second.version_id).changed
    collection=apply(storage,"create_collection",game_id=created.game_id,collection_name="Favorites")
    other=apply(storage,"create_collection",game_id=created.game_id,collection_name="Adventure")
    assert set(LibraryGridAdapter(storage.database).load()[0]["collections"])=={"Favorites","Adventure"}
    assert not apply(storage,"add_to_collection",game_id=created.game_id,collection_id=other.collection_id).changed
    apply(storage,"remove_from_collection",game_id=created.game_id,collection_id=collection.collection_id)
    assert LibraryGridAdapter(storage.database).load()[0]["collections"]==["Adventure"]
    assert len(storage.operations)==6
    for path in storage.operations: storage.checked_operation_backup(path)

def test_confirmation_stale_and_unknown_schema(lab):
    storage,db=lab
    plan=preview_manual_edit(storage,"create_game",title="One",platform="DS")
    with pytest.raises(PermissionError): execute_manual_edit(storage,plan)
    db.create_game("Intervening","PS2")
    with pytest.raises(ValueError,match="changed since"):
        execute_manual_edit(storage,plan,confirmed=True)
    assert not storage.operations
    with sqlite3.connect(storage.database) as con: con.execute("CREATE TABLE unrelated(value)")
    with pytest.raises(ValueError,match="Unreviewed"):
        preview_manual_edit(storage,"create_game",title="One",platform="DS")

def test_manual_history_does_not_prevent_safe_removal(lab):
    storage,db=lab
    created=apply(storage,"create_game",title="Remove Me",platform="PS2")
    coll=apply(storage,"create_collection",game_id=created.game_id,collection_name="Favorites")
    blocked=preview_record_deletion(storage.database,created.game_id)
    assert not blocked.eligible_for_further_review
    apply(storage,"remove_from_collection",game_id=created.game_id,collection_id=coll.collection_id)
    reviewed=preview_record_deletion(storage.database,created.game_id)
    assert reviewed.eligible_for_further_review
    result=execute_record_deletion(storage.database,storage.backups,reviewed,confirmed=True,development_mode=True,storage_context=storage)
    assert not db.list_games()
    restored=preview_record_restoration(storage.database,Path(result.backup_path),result.audit_id)
    execute_record_restoration(storage.database,storage.backups,restored,confirmed=True,development_mode=True,storage_context=storage)
    assert db.list_games()[0]["id"]==created.game_id

def test_queued_preference_not_changed(lab):
    from game_archive_manager.library.acquisition_session import AcquisitionSession
    from game_archive_manager.library.artwork_providers import ArtworkResolver
    storage,db=lab
    gid=db.create_game("Queued","PS2")
    second=db.add_version(gid,"PS3")
    first=next(v["id"] for v in db.list_versions(gid) if v["is_preferred"])
    with AcquisitionSession(layout=storage.layout,destination=None,releases=(),access_rules=(),
         artwork_resolver=ArtworkResolver([],lambda *a,**k:b""),may_use_artwork=lambda _:False,
         max_download_bytes=4096,max_extracted_bytes=4096) as session:
        guarded=ApplicationTitleStorage(storage.layout,session=session)
        session.pipeline.enqueue(first,{"fixture":True})
        plan=preview_manual_edit(guarded,"set_preferred",game_id=gid,version_id=second)
        with pytest.raises(ValueError,match="queued or artwork-linked"):
            execute_manual_edit(guarded,plan,confirmed=True)
        assert next(v["id"] for v in db.list_versions(gid) if v["is_preferred"])==first
        assert session.pipeline.jobs()[0].version_id==first

def test_console_alias_in_title_cannot_create_duplicate(lab):
    storage,db=lab
    db.create_game("Puzzle (PlayStation 2)","PS2")
    with pytest.raises(ValueError,match="already exists"):
        preview_manual_edit(storage,"create_game",title="Puzzle",platform="PS3")

def test_malformed_manual_history_does_not_unlock_removal(lab):
    storage,db=lab
    created=apply(storage,"create_game",title="Keep Me",platform="PS2")
    with sqlite3.connect(storage.database) as con:
        con.execute("UPDATE gam_editor_audit SET before_json='{}'")
    plan=preview_record_deletion(storage.database,created.game_id)
    assert not plan.eligible_for_further_review
    assert any(b.code=="audit_history" for b in plan.blockers)


def test_application_removal_preserves_verified_sibling_and_collections(lab):
    from game_archive_manager.library.digital import DigitalArchive
    storage,db=lab
    created=apply(storage,"create_game",title="Imported Sibling",platform="PS3")
    extra=apply(storage,"add_version",game_id=created.game_id,platform="PS1")
    coll=apply(storage,"create_collection",game_id=created.game_id,collection_name="Favorite")
    digital=DigitalArchive(storage.database)
    digital.initialize()
    digital.mark_imported_verified(created.version_id)
    with sqlite3.connect(storage.database) as con:
        original=tuple(con.execute("SELECT * FROM digital_records"))
        events=tuple(con.execute("SELECT * FROM digital_events"))
    blocked=preview_record_deletion(storage.database,created.game_id,version_id=extra.version_id)
    assert not blocked.eligible_for_further_review
    plan=preview_record_deletion(storage.database,created.game_id,version_id=extra.version_id,application_policy=True)
    assert plan.eligible_for_further_review, plan.as_text()
    with pytest.raises(PermissionError):
        execute_record_deletion(storage.database,storage.backups,plan,confirmed=True,development_mode=True)
    result=execute_record_deletion(storage.database,storage.backups,plan,confirmed=True,development_mode=True,storage_context=storage)
    assert [v["id"] for v in db.list_versions(created.game_id)]==[created.version_id]
    with sqlite3.connect(storage.database) as con:
        assert tuple(con.execute("SELECT * FROM digital_records"))==original
        assert tuple(con.execute("SELECT * FROM digital_events"))==events
        assert tuple(con.execute("SELECT * FROM gam_user_collection_members"))==((coll.collection_id,created.game_id),)
    restore=preview_record_restoration(storage.database,Path(result.backup_path),result.audit_id)
    execute_record_restoration(storage.database,storage.backups,restore,confirmed=True,development_mode=True,storage_context=storage)
    assert {v["id"] for v in db.list_versions(created.game_id)}=={created.version_id,extra.version_id}
    assert not preview_record_deletion(storage.database,created.game_id,application_policy=True).eligible_for_further_review


def test_application_removal_detaches_and_restores_personal_memberships(lab):
    storage,db=lab
    a=apply(storage,"create_game",title="Remove Member",platform="PS2")
    b=apply(storage,"create_game",title="Keep Member",platform="PS2")
    first=apply(storage,"create_collection",game_id=a.game_id,collection_name="Favorites")
    second=apply(storage,"create_collection",game_id=a.game_id,collection_name="Adventure")
    apply(storage,"add_to_collection",game_id=b.game_id,collection_id=first.collection_id)
    plan=preview_record_deletion(storage.database,a.game_id,application_policy=True)
    assert plan.eligible_for_further_review and len(plan.detached_memberships)==2
    result=execute_record_deletion(storage.database,storage.backups,plan,confirmed=True,development_mode=True,storage_context=storage)
    with sqlite3.connect(storage.database) as con:
        assert con.execute("SELECT COUNT(*) FROM gam_user_collections").fetchone()[0]==2
        assert tuple(con.execute("SELECT * FROM gam_user_collection_members"))==((first.collection_id,b.game_id),)
    restore=preview_record_restoration(storage.database,Path(result.backup_path),result.audit_id)
    execute_record_restoration(storage.database,storage.backups,restore,confirmed=True,development_mode=True,storage_context=storage)
    with sqlite3.connect(storage.database) as con:
        assert set(con.execute("SELECT * FROM gam_user_collection_members"))=={(first.collection_id,a.game_id),(first.collection_id,b.game_id),(second.collection_id,a.game_id)}


def test_personal_collection_lifecycle_guards_and_evidence(lab):
    from game_archive_manager.library.collection_management import preview_collection_change,execute_collection_change
    storage,db=lab
    a=apply(storage,"create_game",title="Shared",platform="DS")
    b=apply(storage,"create_game",title="Separate",platform="GBA")
    coll=apply(storage,"create_collection",game_id=a.game_id,collection_name="First")
    other=apply(storage,"create_collection",game_id=a.game_id,collection_name="Other")
    with pytest.raises(ValueError,match="already exists"):
        preview_collection_change(storage,coll.collection_id,new_name="other")
    with pytest.raises(ValueError,match="personal collection"):
        preview_collection_change(storage,"source-package")
    plan=preview_collection_change(storage,coll.collection_id,new_name="Renamed")
    with pytest.raises(PermissionError): execute_collection_change(storage,plan)
    apply(storage,"add_to_collection",game_id=b.game_id,collection_id=coll.collection_id)
    with pytest.raises(ValueError,match="changed since"):
        execute_collection_change(storage,plan,confirmed=True)
    plan=preview_collection_change(storage,coll.collection_id,new_name="Renamed")
    assert set(plan.members)=={a.game_id,b.game_id}
    assert execute_collection_change(storage,plan,confirmed=True)
    records=LibraryGridAdapter(storage.database).load()
    assert all("Renamed" in g["collections"] for g in records)
    delete=preview_collection_change(storage,coll.collection_id)
    assert execute_collection_change(storage,delete,confirmed=True)
    assert len(db.list_games())==2
    with sqlite3.connect(storage.database) as con:
        assert tuple(con.execute("SELECT id,name FROM gam_user_collections"))==((other.collection_id,"Other"),)
        assert tuple(con.execute("SELECT * FROM gam_user_collection_members"))==((other.collection_id,a.game_id),)
        assert con.execute("SELECT COUNT(*) FROM gam_editor_audit WHERE operation IN ('manual_rename_collection','manual_delete_collection')").fetchone()[0]==2
    assert len(storage.operations)==7
    for path in storage.operations: storage.checked_operation_backup(path)


@pytest.mark.parametrize("next_action", ["restore", "reimport"])
def test_imported_history_removal_preserves_backup_and_allows_reimport_or_restore(tmp_path, next_action):
    from contextlib import closing
    from game_archive_manager.application_startup import initialize_library
    from game_archive_manager.library.import_mapping import prepare_import
    from game_archive_manager.library.transactional_import import ImportDecision, execute_approved_import
    from game_archive_manager.library.digital import DigitalArchive
    from test_transactional_import import source
    layout = ApplicationLayout.standard(tmp_path, create=True)
    path = initialize_library(layout)
    library = LibraryDatabase(path)
    src = source(tmp_path, [["Yes","Imported Adventure","PS2","Verified","",""],
                            ["No","Keep This Game","PS3","Verified","",""]])
    def import_file(name):
        plan = prepare_import(src)
        return execute_approved_import(plan, [ImportDecision(row.source_row,"create_game") for row in plan.rows],
                                       database_path=path, backup_directory=tmp_path/name)
    assert import_file("first-import").created_games == 2
    game = next(g for g in library.list_games() if g["title"] == "Imported Adventure")
    gid = game["id"]
    vid = library.list_versions(gid)[0]["id"]
    storage = ApplicationTitleStorage(layout)
    plan = preview_record_deletion(path,gid,application_policy=True)
    assert plan.eligible_for_further_review, plan.as_text()
    expected = dict(plan.detached_import_history)
    assert set(expected) == {"digital_records","digital_events","spreadsheet_import_rows"}
    assert not preview_record_deletion(path,gid).eligible_for_further_review
    result = execute_record_deletion(path,storage.backups,plan,confirmed=True,
                                      development_mode=True,storage_context=storage)
    assert [g["title"] for g in library.list_games()] == ["Keep This Game"]
    with closing(sqlite3.connect(path)) as live, closing(sqlite3.connect(result.backup_path)) as backup:
        for table, rows in expected.items():
            assert all(r in backup.execute(f"SELECT * FROM {table}").fetchall() for r in rows)
            assert not any(r in live.execute(f"SELECT * FROM {table}").fetchall() for r in rows)
        assert live.execute("SELECT COUNT(*) FROM spreadsheet_import_rows").fetchone()==(1,)
        assert live.execute("PRAGMA foreign_key_check").fetchall()==[]
    if next_action == "restore":
        reviewed=preview_record_restoration(path,Path(result.backup_path),result.audit_id)
        execute_record_restoration(path,storage.backups,reviewed,confirmed=True,
                                   development_mode=True,storage_context=storage)
        assert DigitalArchive(path).get_record(vid)["origin"] == "imported"
        with closing(sqlite3.connect(path)) as live:
            for table, rows in expected.items():
                assert all(r in live.execute(f"SELECT * FROM {table}").fetchall() for r in rows)
            assert live.execute("PRAGMA foreign_key_check").fetchall()==[]
    else:
        assert import_file("repeat-import").created_games == 1
        new_game = next(g for g in library.list_games() if g["title"] == "Imported Adventure")
        new_vid = library.list_versions(new_game["id"])[0]["id"]
        assert new_vid != vid and DigitalArchive(path).get_record(new_vid)["origin"] == "imported"
        with pytest.raises(ValueError):
            preview_record_restoration(path,Path(result.backup_path),result.audit_id)
    assert len(library.list_games()) == 2


def test_application_verified_file_never_detached_by_import_removal_policy(tmp_path):
    from game_archive_manager.application_startup import initialize_library
    from game_archive_manager.library.digital import DigitalArchive
    layout = ApplicationLayout.standard(tmp_path,create=True)
    path = initialize_library(layout)
    library=LibraryDatabase(path)
    gid=library.create_game("Actual Archive","PS2")
    vid=library.list_versions(gid)[0]["id"]
    archive=tmp_path/"owned-game.bin"
    archive.write_bytes(b"synthetic game contents")
    DigitalArchive(path).verify_file(vid,archive)
    plan=preview_record_deletion(path,gid,application_policy=True)
    assert not plan.eligible_for_further_review
    assert "dependent_digital_records" in {b.code for b in plan.blockers}
    assert archive.read_bytes()==b"synthetic game contents"

@pytest.mark.parametrize("kind",["single","manifest","remembered"])
def test_explicit_archive_removal_and_restoration_preserve_exact_files(tmp_path,kind):
    from hashlib import sha256
    from game_archive_manager.application_startup import initialize_library,open_session
    from game_archive_manager.library.digital import DigitalArchive
    from game_archive_manager.library.archive_manifest import _manifest
    from game_archive_manager.library.existing_archive import _table
    layout=ApplicationLayout.standard(tmp_path,create=True)
    path=initialize_library(layout)
    lib=LibraryDatabase(path)
    gid=lib.create_game("Verified Archive","PS2")
    vid=lib.list_versions(gid)[0]["id"]
    keep=lib.create_game("Unrelated Archive","PS2")
    keep_vid=lib.list_versions(keep)[0]["id"]
    archive=tmp_path/"archive"; archive.mkdir()
    payload=archive/"game.bin"; original=b"synthetic archive evidence"; payload.write_bytes(original)
    unrelated=tmp_path/"other.bin"; unrelated.write_bytes(b"unrelated")
    dig=DigitalArchive(path); dig.verify_file(keep_vid,unrelated)
    if kind=="manifest":
        evidence=_manifest([],[dict(path=payload.name,size=len(original),sha256=sha256(original).hexdigest())])
        dig.register_manifest(vid,archive,evidence)
    else:
        dig.verify_file(vid,payload)
    if kind=="remembered":
        with sqlite3.connect(path) as db:
            _table(db,create=True)
            db.execute("INSERT INTO existing_archive_locations VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (vid,"volume","archive/game.bin","file-id",len(original),sha256(original).hexdigest(),
                        "mtime",None,"independently confirmed",None))
    with open_session(layout) as session:
        storage=ApplicationTitleStorage(layout,session=session)
        plan=preview_record_deletion(path,gid,application_policy=True,archive_policy=True)
        assert plan.eligible_for_further_review,plan.as_text()
        expected=dict(plan.detached_import_history)
        assert "digital_records" in expected and "digital_events" in expected
        if kind=="manifest": assert "digital_file_manifests" in expected
        if kind=="remembered": assert "existing_archive_locations" in expected
        result=execute_record_deletion(path,storage.backups,plan,confirmed=True,development_mode=True,storage_context=storage)
        assert dig.get_record(vid) is None and dig.get_record(keep_vid)["origin"]=="application"
        assert payload.read_bytes()==original and unrelated.read_bytes()==b"unrelated"
        with sqlite3.connect(result.backup_path) as backup,sqlite3.connect(path) as live:
            for table,rows in expected.items():
                assert all(row in backup.execute(f"SELECT * FROM {table}").fetchall() for row in rows)
                assert not any(row in live.execute(f"SELECT * FROM {table}").fetchall() for row in rows)
        restore=preview_record_restoration(path,Path(result.backup_path),result.audit_id)
        execute_record_restoration(path,storage.backups,restore,confirmed=True,development_mode=True,storage_context=storage)
        with sqlite3.connect(path) as live:
            for table,rows in expected.items():
                assert all(row in live.execute(f"SELECT * FROM {table}").fetchall() for row in rows)
            assert not live.execute("PRAGMA foreign_key_check").fetchall()
        assert payload.read_bytes()==original and unrelated.read_bytes()==b"unrelated"


def test_explicit_archive_removal_refuses_queued_version(tmp_path):
    from game_archive_manager.application_startup import initialize_library,open_session
    from game_archive_manager.library.digital import DigitalArchive
    layout=ApplicationLayout.standard(tmp_path,create=True)
    path=initialize_library(layout)
    lib=LibraryDatabase(path)
    gid=lib.create_game("Protected Archive","PS2"); vid=lib.list_versions(gid)[0]["id"]
    archive=tmp_path/"archive.bin"; archive.write_bytes(b"preserve")
    DigitalArchive(path).verify_file(vid,archive)
    with open_session(layout) as session:
        session.pipeline.enqueue(vid,{"fixture":True})
        storage=ApplicationTitleStorage(layout,session=session)
        plan=preview_record_deletion(path,gid,application_policy=True,archive_policy=True)
        before=path.read_bytes()
        with pytest.raises(ValueError,match="queued or artwork-linked"):
            execute_record_deletion(path,storage.backups,plan,confirmed=True,development_mode=True,storage_context=storage)
        assert path.read_bytes()==before and archive.read_bytes()==b"preserve"
        assert session.pipeline.jobs()[0].version_id==vid

def test_artwork_history_retained_and_exactly_restored(tmp_path):
    from PySide6.QtWidgets import QApplication
    from game_archive_manager.application_startup import initialize_library,open_session
    from test_local_artwork_cache import image_bytes
    app=QApplication.instance() or QApplication([])
    layout=ApplicationLayout.standard(tmp_path,create=True);path=initialize_library(layout)
    lib=LibraryDatabase(path);gid=lib.create_game("With Artwork","DS");vid=lib.list_versions(gid)[0]["id"]
    with open_session(layout) as session:
        storage=ApplicationTitleStorage(layout,session=session)
        for color in ("red","blue"):
            games=session.adapter.load()
            plan=session.cache.preview_assignment(games,vid,image_bytes(color),source_label=color+".png")
            session.cache.assign(games,plan,confirmed=True,front_cover_confirmed=True,rights_confirmed=True)
        history=session.cache.history(vid)
        assert len(history)==2
        plan=preview_record_deletion(path,gid,application_policy=True,archive_policy=True)
        result=execute_record_deletion(path,storage.backups,plan,confirmed=True,development_mode=True,storage_context=storage)
        assert not lib.list_games() and session.cache.history(vid)==history
        assert vid not in session.cache.load(session.adapter.load()).images
        restore=preview_record_restoration(path,Path(result.backup_path),result.audit_id)
        assert dict(restore.retained_artwork_history).keys()=={vid}
        # Refuse if the cache no longer proves the exact history.
        from unittest.mock import patch
        before=path.read_bytes()
        with patch.object(session.cache,"history",return_value=history[-1:]),pytest.raises(ValueError,match="history differs"):
            execute_record_restoration(path,storage.backups,restore,confirmed=True,development_mode=True,storage_context=storage)
        assert path.read_bytes()==before
        execute_record_restoration(path,storage.backups,restore,confirmed=True,development_mode=True,storage_context=storage)
        assert session.cache.history(vid)==history
        assert vid in session.cache.load(session.adapter.load()).images

@pytest.mark.parametrize("interrupt",["none","before-ledger-commit","different-job"])
def test_pending_artwork_removal_cancel_and_startup_recovery(tmp_path,interrupt):
    from uuid import uuid4
    from game_archive_manager.application_startup import initialize_library,open_session
    from game_archive_manager.library.artwork_removal_recovery import CANCELLATION
    layout=ApplicationLayout.standard(tmp_path,create=True);path=initialize_library(layout)
    lib=LibraryDatabase(path);gid=lib.create_game("Pending Artwork","DS");vid=lib.list_versions(gid)[0]["id"]
    keep=lib.create_game("Keep Pending","DS");keep_vid=lib.list_versions(keep)[0]["id"]
    with open_session(layout) as session:
        session.artwork_pipeline.enqueue_artwork([vid,keep_vid])
        old={job.version_id:job for job in session.artwork_pipeline.jobs()}
        storage=ApplicationTitleStorage(layout,session=session,resume=True)
        storage.create_session_baseline()
        plan=preview_record_deletion(path,gid,application_policy=True,archive_policy=True)
        result=execute_record_deletion(path,storage.backups,plan,confirmed=True,development_mode=True,storage_context=storage)
        jobs={job.version_id:job for job in session.artwork_pipeline.jobs()}
        assert jobs[vid].state=="failed" and jobs[vid].error==CANCELLATION
        assert jobs[vid].job_id==old[vid].job_id and jobs[keep_vid]==old[keep_vid]
        assert not any(g["id"]==gid for g in lib.list_games())
        if interrupt!="none":
            # Simulate original pending ledger surviving a power loss after the catalog commit.
            # A different stable job ID must never be cancelled from the prior audit.
            with session.artwork_pipeline._transaction() as db:
                db.execute("UPDATE pipeline_jobs SET state='pending',error=NULL,job_id=? WHERE version_id=?",
                           (old[vid].job_id if interrupt=="before-ledger-commit" else uuid4().hex,vid))
    with open_session(layout) as reopened:
        jobs={job.version_id:job for job in reopened.artwork_pipeline.jobs()}
        assert jobs[keep_vid]==old[keep_vid]
        if interrupt=="different-job":
            assert jobs[vid].state=="pending"
        else:
            assert jobs[vid].state=="failed" and jobs[vid].error==CANCELLATION
            storage=ApplicationTitleStorage(layout,session=reopened,resume=True)
            restore=preview_record_restoration(path,Path(result.backup_path),result.audit_id)
            execute_record_restoration(path,storage.backups,restore,confirmed=True,development_mode=True,storage_context=storage)
            assert lib.list_versions(gid)[0]["id"]==vid
            assert reopened.artwork_pipeline.enqueue_artwork([vid],retry_failed=True)==1


def test_running_artwork_removal_defers_without_mutation(tmp_path):
    from game_archive_manager.application_startup import initialize_library,open_session
    layout=ApplicationLayout.standard(tmp_path,create=True);path=initialize_library(layout)
    lib=LibraryDatabase(path);gid=lib.create_game("Active Artwork","DS");vid=lib.list_versions(gid)[0]["id"]
    with open_session(layout) as session:
        session.artwork_pipeline.enqueue_artwork([vid])
        with session.artwork_pipeline._transaction() as db:
            db.execute("UPDATE pipeline_jobs SET state='running',token='active-test' WHERE version_id=?",(vid,))
        storage=ApplicationTitleStorage(layout,session=session)
        before=path.read_bytes();plan=preview_record_deletion(path,gid,application_policy=True,archive_policy=True)
        with pytest.raises(ValueError,match="Finish active artwork"):
            execute_record_deletion(path,storage.backups,plan,confirmed=True,development_mode=True,storage_context=storage)
        assert path.read_bytes()==before and session.artwork_pipeline.jobs()[0].state=="running"


def test_explicit_record_removal_recovers_physical_holding_and_keeps_sibling(tmp_path):
    from game_archive_manager.application_startup import initialize_library,open_session
    from game_archive_manager.library.physical import PhysicalCollection
    layout=ApplicationLayout.standard(tmp_path,create=True)
    path=initialize_library(layout)
    lib=LibraryDatabase(path)
    gid=lib.create_game("Physical fixture","PS2")
    vid=lib.list_versions(gid)[0]["id"]
    # Add the other console through the supported manual transaction.
    with open_session(layout) as session:
        storage=ApplicationTitleStorage(layout,session=session)
        add=preview_manual_edit(storage,"add_version",game_id=gid,platform="PS3")
        execute_manual_edit(storage,add,confirmed=True)
        other=next(v["id"] for v in lib.list_versions(gid) if v["id"]!=vid)
        physical=PhysicalCollection(path)
        physical.set_copies(vid,"Owner One",3)
        physical.set_copies(vid,"Owner Two",1)
        physical.set_copies(other,"Owner One",2)
        assert not preview_record_deletion(path,gid,version_id=vid,replacement_preferred_version_id=other,
                                           application_policy=True).eligible_for_further_review
        plan=preview_record_deletion(path,gid,version_id=vid,replacement_preferred_version_id=other,
                                     application_policy=True,archive_policy=True)
        assert plan.eligible_for_further_review,plan.as_text()
        assert set(dict(plan.detached_import_history)["physical_copies"])=={
            (vid,"Owner One",3),(vid,"Owner Two",1)}
        result=execute_record_deletion(path,storage.backups,plan,confirmed=True,development_mode=True,storage_context=storage)
        assert not physical.list_copies(vid)
        assert len(physical.list_copies(other))==1
        with sqlite3.connect(result.backup_path) as backup:
            assert set(backup.execute("SELECT * FROM physical_copies WHERE version_id=?",(vid,)))=={
                (vid,"Owner One",3),(vid,"Owner Two",1)}
        restore=preview_record_restoration(path,Path(result.backup_path),result.audit_id)
        execute_record_restoration(path,storage.backups,restore,confirmed=True,development_mode=True,storage_context=storage)
        with sqlite3.connect(path) as db:
            assert set(db.execute("SELECT * FROM physical_copies"))=={
                (vid,"Owner One",3),(vid,"Owner Two",1),(other,"Owner One",2)}
            assert not db.execute("PRAGMA foreign_key_check").fetchall()

def test_renamed_game_removal_retains_alias_and_audit_and_restores(lab):
    from game_archive_manager.library.editor_rename import LibraryTitleEditor
    storage, db = lab
    gid = db.create_game("Old Name", "PS2")
    service = LibraryTitleEditor(storage.database, storage.backups, development_mode=True, storage_context=storage)
    assert service.rename_game(gid, "Corrected Name", confirmed=True).changed
    assert service.add_source_alias(gid, "Second Label", platform="PS2", confirmed=True).changed
    with sqlite3.connect(storage.database) as con:
        audits = tuple(con.execute("SELECT * FROM gam_editor_audit ORDER BY rowid"))
        aliases = tuple(con.execute("SELECT * FROM game_title_aliases ORDER BY id"))
    plan = preview_record_deletion(storage.database, gid, application_policy=True, archive_policy=True)
    assert plan.eligible_for_further_review, plan.as_text()
    assert dict(plan.detached_import_history)["game_title_aliases"] == aliases
    result = execute_record_deletion(storage.database, storage.backups, plan, confirmed=True,
                                     development_mode=True, storage_context=storage)
    with sqlite3.connect(storage.database) as con:
        assert tuple(con.execute("SELECT * FROM gam_editor_audit ORDER BY rowid"))[:len(audits)] == audits
        assert not tuple(con.execute("SELECT * FROM game_title_aliases"))
    assert not db.list_games()
    preview = preview_record_restoration(storage.database,result.backup_path,result.audit_id)
    execute_record_restoration(storage.database, storage.backups, preview, confirmed=True,
                               development_mode=True, storage_context=storage)
    assert db.list_games()[0]["id"] == gid
    with sqlite3.connect(storage.database) as con:
        assert tuple(con.execute("SELECT * FROM game_title_aliases ORDER BY id")) == aliases
        assert tuple(con.execute("SELECT * FROM gam_editor_audit ORDER BY rowid"))[:len(audits)] == audits


def test_renamed_game_restoration_refuses_reused_alias(lab):
    from game_archive_manager.library.editor_rename import LibraryTitleEditor
    storage, db = lab
    gid = db.create_game("Old Label", "PS2")
    service = LibraryTitleEditor(storage.database, storage.backups, development_mode=True, storage_context=storage)
    assert service.rename_game(gid, "New Label", confirmed=True).changed
    plan = preview_record_deletion(storage.database, gid, application_policy=True, archive_policy=True)
    result = execute_record_deletion(storage.database, storage.backups, plan, confirmed=True,
                                     development_mode=True, storage_context=storage)
    db.create_game("Old Label", "PS3")
    with pytest.raises(ValueError,match="competing source alias"):
        preview_record_restoration(storage.database,result.backup_path,result.audit_id)

def test_batch_new_existing_collection_and_atomic_backup(lab):
    from game_archive_manager.library.manual_library import preview_manual_batch,execute_manual_batch
    storage,db=lab
    rows=[dict(title="Batch One",platform="PlayStation 2"),dict(title="Batch Two",platform="GBA")]
    plan=preview_manual_batch(storage,rows,collection_name="Series")
    with pytest.raises(PermissionError):
        execute_manual_batch(storage,plan)
    ids=execute_manual_batch(storage,plan,confirmed=True)
    assert len(ids)==2 and len(storage.operations)==1
    assert {r["title"]:r["collections"] for r in LibraryGridAdapter(storage.database).load()}=={
        "Batch One":["Series"],"Batch Two":["Series"]}
    storage.checked_operation_backup(next(iter(storage.operations)))
    other=preview_manual_batch(storage,[dict(title="Batch Three",platform="DS")],collection_id=plan.collection_id)
    third,=execute_manual_batch(storage,other,confirmed=True)
    assert len(storage.operations)==2
    assert LibraryGridAdapter(storage.database).load(game_id=third)[0]["collections"]==["Series"]
    deletion=preview_record_deletion(storage.database,ids[0],application_policy=True,archive_policy=True)
    assert deletion.eligible_for_further_review


def test_batch_duplicate_stale_and_fault_rollback(lab,monkeypatch):
    from game_archive_manager.library import manual_library as manual
    storage,db=lab
    rows=[dict(title="One",platform="GBA"),dict(title="Two",platform="DS")]
    with pytest.raises(ValueError,match="Duplicate"):
        manual.preview_manual_batch(storage,[rows[0],dict(title="One (GBA version)",platform="GBA")])
    plan=manual.preview_manual_batch(storage,rows)
    db.create_game("Intervening","Wii")
    with pytest.raises(ValueError,match="changed since"):
        manual.execute_manual_batch(storage,plan,confirmed=True)
    plan=manual.preview_manual_batch(storage,rows,collection_name="Series")
    original=manual._write
    def fault(db,request):
        original(db,request)
        if request.operation=="add_to_collection":
            raise RuntimeError("simulated failure")
    monkeypatch.setattr(manual,"_write",fault)
    with pytest.raises(RuntimeError,match="simulated failure"):
        manual.execute_manual_batch(storage,plan,confirmed=True)
    assert [row["title"] for row in db.list_games()]==["Intervening"]
    assert not LibraryGridAdapter(storage.database).load()[0].get("collections")
