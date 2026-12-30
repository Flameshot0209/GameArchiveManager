from pathlib import Path
import pytest
from test_existing_archive import fixture
from test_manifest_migration import make_archive
from test_connected_library import qapp
from game_archive_manager.library.archive_migration import preview,migrate
from game_archive_manager.library import migrated_source_cleanup as c

pytestmark=pytest.mark.skipif(__import__("sys").platform!="win32",reason="Native Windows migration cleanup")

def moved(fixture,tmp_path):
    session,lib,vid,other,game=fixture
    session.digital.verify_file(vid,game)
    dest=tmp_path/"replacement";dest.mkdir()
    src,target,_,items=preview(session,game.parent,dest)
    path=Path(migrate(session,src,target,items[0],confirmed=True))
    receipt,=c.receipts(session)
    return session,vid,other,game,path,receipt[0]

def test_cleanup_single(fixture,tmp_path):
    session,vid,other,game,path,rid=moved(fixture,tmp_path)
    original=session.digital.get_record(vid);data=path.read_bytes()
    plan=c.review(session,rid)
    assert game.exists() and plan.present==(0,)
    with pytest.raises(PermissionError):c.cleanup(session,plan)
    assert c.cleanup(session,plan,confirmed=True)==((str(game),),())
    assert not game.exists() and path.read_bytes()==data
    assert session.digital.get_record(vid)==original and not c.receipts(session)
    with pytest.raises(ValueError):c.cleanup(session,plan,confirmed=True)

@pytest.mark.parametrize("mode",["source","destination","registration","source_reused","cancel","busy"])
def test_cleanup_refuses_changed_evidence(fixture,tmp_path,mode):
    session,vid,other,game,path,rid=moved(fixture,tmp_path)
    plan=c.review(session,rid)
    if mode=="source":game.write_bytes(b"changed")
    elif mode=="destination":path.write_bytes(b"changed")
    elif mode=="registration":
        with session.digital._connect() as db:db.execute("UPDATE digital_records SET sha256=? WHERE version_id=?",("a"*64,vid))
    elif mode=="source_reused":session.digital.verify_file(other,game)
    if mode=="busy":
        with session.archive_review_operation(),pytest.raises(RuntimeError):c.cleanup(session,plan,confirmed=True)
    else:
        with pytest.raises((ValueError,OSError)):c.cleanup(session,plan,confirmed=True,cancelled=lambda:mode=="cancel")
    assert game.exists()

def test_already_absent_not_counted(fixture,tmp_path):
    session,vid,other,game,path,rid=moved(fixture,tmp_path)
    game.unlink()
    plan=c.review(session,rid)
    assert not plan.present and plan.absent==(0,)
    assert c.cleanup(session,plan,confirmed=True)==((),(str(game),))
    assert path.exists()

@pytest.mark.parametrize("mode",["success","changed_target","interruption"])
def test_manifest_cleanup(fixture,tmp_path,mode,monkeypatch):
    session,vid,root,contents,evidence=make_archive(fixture)
    dest=tmp_path/"replacement";dest.mkdir()
    src,target,_,items=preview(session,root.parent,dest)
    result=Path(migrate(session,src,target,items[0],confirmed=True))
    rid=c.receipts(session)[0][0]
    (root/"unrecognized.txt").write_bytes(b"retain")
    plan=c.review(session,rid)
    if mode=="changed_target":
        (result/"data.bin").write_bytes(b"bad")
        with pytest.raises((ValueError,OSError)):c.cleanup(session,plan,confirmed=True)
        assert all((root/name).exists() for name in contents)
        return
    if mode=="interruption":
        original=c._exclusive_partial
        def fail(src,**kw):
            if Path(src.observed_path).name=="second.iso":raise OSError("Synthetic interruption")
            return original(src,**kw)
        monkeypatch.setattr(c,"_exclusive_partial",fail)
        with pytest.raises(OSError):c.cleanup(session,plan,confirmed=True)
        assert not (root/"data.bin").exists()
        monkeypatch.setattr(c,"_exclusive_partial",original)
        plan=c.review(session,rid)
        assert plan.removed
    c.cleanup(session,plan,confirmed=True)
    assert all(not (root/name).exists() for name in contents)
    assert root.is_dir() and (root/"unrecognized.txt").read_bytes()==b"retain"
    assert all((result/name).read_bytes()==data for name,data in contents.items())
    assert not c.receipts(session)

def test_cleanup_panel(fixture,tmp_path,qapp):
    from game_archive_manager.library.migrated_source_cleanup_panel import MigratedSourceCleanupPanel
    session,vid,other,game,path,rid=moved(fixture,tmp_path)
    panel=MigratedSourceCleanupPanel(session)
    assert panel.items.currentData()==rid and panel.review_button.isEnabled()
    assert not panel.remove_button.isEnabled()
    panel._plan=c.review(session,rid);panel._state()
    assert panel.remove_button.isEnabled()
    panel.search.setText("no such path");assert not panel.remove_button.isEnabled()
    assert game.exists() and panel.close()


def test_split_package_cleanup_and_restart(tmp_path):
    import time
    from test_package_acquisition import fixture as package_fixture
    from test_application_acquisition_session import _wait
    from game_archive_manager.library.acquisition_session import AcquisitionSession
    from game_archive_manager.library.archive_migration import canonical_migration_registered
    layout,library,digital,params,release=package_fixture(tmp_path,"distinct")
    dest=tmp_path/"replacement";dest.mkdir()
    with AcquisitionSession(layout=layout,**params) as session:
        session.queue_console("PS2");session.start()
        job,=_wait(session.pipeline);assert job.state=="complete",job.error
        session.stop_after_current()
        deadline=time.monotonic()+5
        while session.pipeline.worker_state()!="stopped" and time.monotonic()<deadline:time.sleep(.02)
        src,target,_,items=preview(session,params["destination"],dest)
        item,=items
        source=Path(item.path)
        output=Path(migrate(session,src,target,item,confirmed=True))
        expected={r["version_id"]:r["file_path"] for r in digital.list_verified()}
        rid=c.receipts(session)[0][0]
        plan=c.review(session,rid)
        removed,absent=c.cleanup(session,plan,confirmed=True)
        assert removed and not absent and all(not Path(p).exists() for p in removed)
        assert source.is_dir() and output.is_dir() and canonical_migration_registered(digital,job)
    with AcquisitionSession(layout=layout,**params) as session:
        assert not session.relocation_issues
        assert {r["version_id"]:r["file_path"] for r in digital.list_verified()}==expected
        assert all(Path(p).is_file() for p in expected.values())
