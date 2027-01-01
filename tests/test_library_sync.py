"""Closed-edition sync, recoverable publication and safety on isolated fixtures."""
from pathlib import Path
import sqlite3

import pytest
from game_archive_manager.core import library_sync as sync
from game_archive_manager.core.library_clone import stage_closed_library_clone
from game_archive_manager.core.library_sync_baseline import compare_for_pull, logical_state, read_baselines
from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.core.portable_bootstrap import package_use_lock, inventory
from game_archive_manager.core.standard_data_removal import _plan, remove_standard_data
from game_archive_manager.application_startup import initialize_library, open_session
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.application_title_storage import ApplicationTitleStorage, read_editor_receipt
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from test_library_clone import parents
from test_local_artwork_cache import qapp, image_bytes


def paired(tmp_path, mode="standard"):
    src,dst,source=parents(tmp_path,mode)
    lib=LibraryDatabase(source.library_database())
    gid=lib.create_game("Original","PS2")
    vid=lib.list_versions(gid)[0]["id"]
    other="portable" if mode=="standard" else "standard"
    with open_session(source):
        pass
    with stage_closed_library_clone(src,mode,dst,other,confirmed=True) as clone:
        target=clone.publish()
    return source,target,gid,vid


def pull(source,target):
    return sync.pull_library(source.root.parent,source.mode,target.root.parent,target.mode,confirmed=True)


@pytest.mark.parametrize("mode",["standard","portable"])
def test_fast_forward_bidirectional_queue_and_recovery(tmp_path,qapp,mode):
    source,target,gid,vid=paired(tmp_path,mode)
    with open_session(target) as session:
        session.pipeline.enqueue(vid,{"fixture":True})
        (target.directory("staging")/"unrelated.bin").write_bytes(b"archive staging untouched")
        store=ApplicationTitleStorage(target,session=session,resume=True)
        store.create_session_baseline()
    assert compare_for_pull(source,target)[0]=="same"
    queue_before=target.queue_database().read_bytes()
    old_lib=target.library_database().read_bytes()
    old_receipt=(target.directory("library")/"title-editor-session.json").read_bytes()
    other=LibraryDatabase(source.library_database()).create_game("New release","DS")
    with open_session(source) as session:
        store=ApplicationTitleStorage(source,session=session,resume=True)
        store.create_session_baseline()
        other_vid=LibraryDatabase(source.library_database()).list_versions(other)[0]["id"]
        plan=session.cache.preview_assignment(session.adapter.load(),other_vid,image_bytes("red"),source_label="fixture.png")
        session.cache.assign(session.adapter.load(),plan,confirmed=True,front_cover_confirmed=True,rights_confirmed=True)
    source_before=inventory(source.root)
    status,backup=pull(source,target)
    assert status=="updated" and backup.is_dir()
    assert inventory(source.root)==source_before
    assert target.queue_database().read_bytes()==queue_before
    assert (target.directory("staging")/"unrelated.bin").read_bytes()==b"archive staging untouched"
    assert (backup/"library/master.sqlite3").read_bytes()==old_lib
    assert (backup/"library/title-editor-session.json").read_bytes()==old_receipt
    assert logical_state(source)==logical_state(target)
    assert read_baselines(target)["peers"][source.layout_id]["generation"]==2
    rebound,_=read_editor_receipt(target)
    assert rebound["layout_id"]==target.layout_id
    with open_session(target) as session:
        assert len(session.pipeline.jobs())==1
        assert other_vid in session.cache.load(session.adapter.load()).images
        assert ApplicationTitleStorage(target,session=session,resume=True).checked_baseline().is_file()
    assert pull(source,target)==("same",None)
    LibraryDatabase(target.library_database()).create_game("Reverse update","GBA")
    status,_=pull(target,source)
    assert status=="updated" and logical_state(source)==logical_state(target)
    assert read_baselines(source)["peers"][target.layout_id]["generation"]==3


def test_conflict_unrelated_and_protected_queue_refused(tmp_path):
    source,target,gid,vid=paired(tmp_path)
    with open_session(target) as session:
        session.pipeline.enqueue(vid,{"fixture":True})
    with sqlite3.connect(source.library_database()) as db:
        db.execute("UPDATE games SET title='Changed identity' WHERE id=?",(gid,))
    before=inventory(target.root)
    with pytest.raises(ValueError,match="linked to local queue"):
        pull(source,target)
    assert inventory(target.root)==before
    LibraryDatabase(target.library_database()).create_game("Local change","DS")
    assert pull(source,target)==("conflict",None)
    assert pull(target,source)==("conflict",None)
    unrelated=tmp_path/"unrelated"
    unrelated.mkdir()
    fresh=ApplicationLayout.portable(unrelated,create=True)
    initialize_library(fresh)
    assert pull(source,fresh)==("unrelated",None)
    with package_use_lock(source.root.parent,state=True),pytest.raises(RuntimeError,match="already running"):
        pull(source,target)


class Interrupted(BaseException):
    pass


@pytest.mark.parametrize("boundary",range(1,7))
def test_recover_after_each_publication_rename(tmp_path,monkeypatch,boundary):
    source,target,gid,vid=paired(tmp_path)
    LibraryDatabase(source.library_database()).create_game("New release","DS")
    before=logical_state(target)
    old_dirs={name:sync._evidence(target.root/name) for name in sync._NAMES}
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
            pull(source,target)
    with package_use_lock(target.root.parent,state=True):
        recovered=sync.recover_pending_sync(target.root.parent,target.mode)
    assert recovered==(boundary<6)
    assert logical_state(target)==(before if boundary<6 else logical_state(source))
    if boundary<6:
        assert {name:sync._evidence(target.root/name) for name in sync._NAMES}==old_dirs
    assert not sync.recover_pending_sync(target.root.parent,target.mode)


def test_history_removal_only_verified_application_data(tmp_path):
    source,target,_,_=paired(tmp_path,"portable")
    LibraryDatabase(source.library_database()).create_game("New release","DS")
    status,backup=pull(source,target)
    assert status=="updated"
    files,dirs=_plan(target)
    assert any(name.startswith("sync-history/") and name.endswith("master.sqlite3") for name in files)
    external=tmp_path/"game.bin"
    external.write_bytes(b"keep")
    unfamiliar=backup/"artwork"/"unfamiliar.bin"
    unfamiliar.write_bytes(b"retain")
    with pytest.raises(ValueError,match="evidence differs"):
        remove_standard_data(target.root.parent,confirmed=True,confirm_data_loss=True)
    assert unfamiliar.exists()
    unfamiliar.unlink()
    from game_archive_manager.library.artwork_retry_policy import mark_retried
    mark_retried(target)
    # Standalone uninstaller must recognize real used-state history and retry
    # markers without the original runtime, PySide6 or host site-packages.
    from test_standard_data_removal import detached_data_removal
    detached_data_removal(tmp_path, target.root.parent)
    assert not target.root.exists() and source.root.exists()
    assert external.read_bytes()==b"keep"

@pytest.mark.parametrize("mode",["standard","portable"])
def test_actual_entrypoint_retrieves_after_state_lease_released(tmp_path,qapp,monkeypatch,mode):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QMessageBox
    from game_archive_manager import application_startup
    from game_archive_manager.app import MainWindow
    from game_archive_manager import library_sync_ui
    source,target,_,_=paired(tmp_path,mode)
    LibraryDatabase(source.library_database()).create_game("Transferred","GBA")
    calls,errors=[],[]
    # Keep the actual production entrypoint but isolate external artwork requests.
    monkeypatch.setattr(application_startup,"open_session",lambda layout,**kw:open_session(layout,automatic_artwork=False))
    monkeypatch.setattr(QMessageBox,"question",lambda *a,**k:QMessageBox.StandardButton.Yes)
    def run(request,parent):
        calls.append((request,parent))
        assert sync.pull_library(request.source,request.source_mode,parent,request.target_mode,confirmed=True,merge=True)[0]=="merged"
    monkeypatch.setattr(library_sync_ui,"run_library_sync",run)
    def ready():
        def perform():
            try:
                window=next(w for w in qapp.topLevelWidgets() if isinstance(w,MainWindow) and w.isVisible())
                panel=window.application_library_view.connected_panel
                panel.library_sync_button.click()
                tab=panel.library_sync_panel
                assert tab.source_mode==source.mode
                tab.source.setText(str(source.root.parent))
                tab.retrieve.click()
                assert window.library_sync_request.source==source.root.parent
            except Exception as exc:
                errors.append(exc)
                qapp.exit(1)
        QTimer.singleShot(0,perform)
    arg="--portable-root" if target.mode=="portable" else "--standard-data"
    watchdog=QTimer(); watchdog.setSingleShot(True); watchdog.timeout.connect(lambda:qapp.exit(2)); watchdog.start(10000)
    try:
        assert application_startup.main([arg,str(target.root.parent),"--qualification"],ready_callback=ready)==0,errors
    finally:
        watchdog.stop()
    assert not errors and len(calls)==1
    assert logical_state(source)==logical_state(target)


def test_startup_recovers_missing_live_directory(tmp_path,qapp,monkeypatch):
    from game_archive_manager.application_startup import main
    source,target,_,_=paired(tmp_path)
    LibraryDatabase(source.library_database()).create_game("New release","DS")
    before=logical_state(target)
    real=sync._move
    calls=[]
    def interrupt(a,b):
        real(a,b)
        calls.append((a,b))
        if len(calls)==2:
            raise Interrupted
    with monkeypatch.context() as patch:
        patch.setattr(sync,"_move",interrupt)
        with pytest.raises(Interrupted):
            pull(source,target)
    assert not (target.root/"library").exists()
    assert main(["--portable-root",str(target.root.parent),"--qualification","--smoke"])==0
    assert logical_state(target)==before


def test_tampered_interruption_refuses_without_more_renames(tmp_path,monkeypatch):
    source,target,_,_=paired(tmp_path)
    LibraryDatabase(source.library_database()).create_game("New release","DS")
    real=sync._move
    calls=[]
    def interrupt(a,b):
        real(a,b)
        calls.append((a,b))
        if len(calls)==2:
            raise Interrupted
    with monkeypatch.context() as patch:
        patch.setattr(sync,"_move",interrupt)
        with pytest.raises(Interrupted):
            pull(source,target)
    txn=next((target.root/"sync-history").iterdir())
    unknown=txn/"new"/"artwork"/"unfamiliar.bin"
    unknown.write_bytes(b"do not modify")
    with pytest.raises(ValueError,match="evidence changed"):
        sync.recover_pending_sync(target.root.parent,target.mode)
    assert not (target.root/"library").exists() and unknown.read_bytes()==b"do not modify"
    assert (txn/"old"/"library"/"master.sqlite3").exists()


def test_secondary_package_member_identity_is_protected(tmp_path):
    source,target,_,vid=paired(tmp_path)
    # Establish a common baseline with a second member by sync first.
    member=LibraryDatabase(source.library_database()).create_game("Companion","PS2")
    member_vid=LibraryDatabase(source.library_database()).list_versions(member)[0]["id"]
    assert pull(source,target)[0]=="updated"
    with open_session(target) as session:
        session.pipeline.enqueue(vid,{"package":{"members":[{"version_id":vid},{"version_id":member_vid}]}})
    with sqlite3.connect(source.library_database()) as db:
        db.execute("UPDATE games SET title='Changed secondary member' WHERE id=?",(member,))
    before=inventory(target.root)
    with pytest.raises(ValueError,match="linked to local queue"):
        pull(source,target)
    assert inventory(target.root)==before

def test_terminal_orphan_artwork_history_does_not_block_unrelated_sync(tmp_path,qapp):
    from game_archive_manager.library.record_deletion import preview_record_deletion,execute_record_deletion
    source,target,gid,vid=paired(tmp_path)
    with open_session(source) as session:
        games=session.adapter.load()
        plan=session.cache.preview_assignment(games,vid,image_bytes("red"),source_label="fixture.png")
        session.cache.assign(games,plan,confirmed=True,front_cover_confirmed=True,rights_confirmed=True)
        storage=ApplicationTitleStorage(source,session=session)
        removal=preview_record_deletion(storage.database,gid,application_policy=True,archive_policy=True)
        execute_record_deletion(storage.database,storage.backups,removal,confirmed=True,development_mode=True,storage_context=storage)
    assert pull(source,target)[0]=="updated"
    with open_session(target) as session:
        session.artwork_pipeline.enqueue_artwork([vid])
        with session.artwork_pipeline._transaction() as db:
            db.execute("UPDATE pipeline_jobs SET state='failed',error='historical fixture' WHERE version_id=?",(vid,))
    queue=target.directory("queues")/"artwork.sqlite3"
    before=queue.read_bytes()
    LibraryDatabase(source.library_database()).create_game("Other update","GBA")
    assert pull(source,target)[0]=="updated"
    assert queue.read_bytes()==before
