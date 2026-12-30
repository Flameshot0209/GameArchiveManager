from pathlib import Path
import pytest
from test_existing_archive import fixture, candidates
from game_archive_manager.library.existing_archive import associate,remembered,recheck_remembered
from game_archive_manager.library.archive_migration import preview,migrate,canonical_migration_registered
from game_archive_manager.library.acquisition_session import AcquisitionSession
from test_package_acquisition import fixture as package_fixture
from test_application_acquisition_session import _wait

pytestmark=pytest.mark.skipif(__import__('sys').platform!='win32',reason='Native Windows archive fixtures')

def test_native_migration_preserves_record_and_source(fixture,tmp_path):
    session,lib,vid,other,game=fixture
    result,candidate,target=candidates(session,game)
    associate(session,result,candidate,target,reason='Approved synthetic title',confirmed=True)
    before=session.digital.get_record(vid)
    dest=tmp_path/'replacement';dest.mkdir()
    src,folder,free,items=preview(session,game.parent,dest)
    item,=items
    assert not item.reason
    path=migrate(session,src,folder,item,confirmed=True)
    assert Path(path).read_bytes()==game.read_bytes()
    after=session.digital.get_record(vid)
    assert {**before,'file_path':path}==after
    assert len(session.digital.history(vid))==2
    saved,=remembered(session.digital)
    assert 'Approved synthetic title' in saved['reason']
    assert recheck_remembered(session,saved,confirmed=True)==(path,1)
    assert not preview(session,game.parent,dest)[3]

@pytest.mark.parametrize('mode',['cancel','corrupt','collision','stale','unapproved','busy'])
def test_migration_refuses_unsafe_paths(fixture,tmp_path,mode):
    session,lib,vid,other,game=fixture
    session.digital.verify_file(vid,game)
    before=session.digital.get_record(vid)
    dest=tmp_path/'replacement';dest.mkdir()
    src,folder,free,items=preview(session,game.parent,dest)
    item,=items
    args={'confirmed':True}
    if mode=='cancel':args['cancelled']=lambda:True
    elif mode=='corrupt':game.write_bytes(b'changed')
    elif mode=='collision':(dest/game.name).write_bytes(b'foreign')
    elif mode=='stale':
        with session.digital._connect() as db:
            db.execute("UPDATE games SET title='Renamed' WHERE id=(SELECT game_id FROM game_versions WHERE id=?)",(vid,))
    elif mode=='unapproved':args['confirmed']=False
    if mode=='busy':
        with session.archive_review_operation():
            with pytest.raises(RuntimeError):migrate(session,src,folder,item,**args)
    else:
        with pytest.raises((OSError,PermissionError,ValueError)):migrate(session,src,folder,item,**args)
    assert session.digital.get_record(vid)==before
    assert game.exists()
    if mode=='collision':assert (dest/game.name).read_bytes()==b'foreign'
    else:assert not list(dest.iterdir())

def test_interrupted_publication_retry_matches_exact_digest(fixture,tmp_path):
    session,lib,vid,other,game=fixture
    session.digital.verify_file(vid,game)
    dest=tmp_path/'replacement';dest.mkdir()
    (dest/game.name).write_bytes(game.read_bytes())
    src,folder,free,items=preview(session,game.parent,dest)
    item,=items
    with pytest.raises(FileExistsError):migrate(session,src,folder,item,confirmed=True)
    assert migrate(session,src,folder,item,confirmed=True,retry=True)==str(dest/game.name)
    assert game.exists()

@pytest.mark.parametrize('mode',['shared','distinct'])
def test_acquired_package_migration_and_restart(tmp_path,mode):
    layout,library,digital,params,release=package_fixture(tmp_path,mode)
    replacement=tmp_path/'replacement';replacement.mkdir()
    with AcquisitionSession(layout=layout,**params) as session:
        session.queue_console('PS2');session.start()
        job,=_wait(session.pipeline)
        assert job.state=='complete',job.error
        session.stop_after_current()
        import time
        deadline=time.monotonic()+5
        while session.pipeline.worker_state()!='stopped' and time.monotonic()<deadline:time.sleep(.02)
        src,dest,free,items=preview(session,params['destination'],replacement)
        originals=[Path(row['file_path']) for row in digital.list_verified()]
        item,=items
        assert not item.reason,item.reason
        path=migrate(session,src,dest,item,confirmed=True)
        assert canonical_migration_registered(digital,job)
        assert all(p.exists() for p in originals)
        expected={m.version_id:str(Path(path).joinpath(*m.path.split("/"))) if mode=="distinct" else path for m in release.package_members}
        assert {row['version_id']:row['file_path'] for row in digital.list_verified()}==expected
        assert all(Path(p).is_file() for p in expected.values())
        if mode=="distinct":
            saved=remembered(digital)[0]
            assert recheck_remembered(session,saved,confirmed=True)==(expected[saved["version_id"]],2)
            second=tmp_path/"second-replacement";second.mkdir()
            src2,target2,_,items2=preview(session,replacement,second)
            item2,=items2
            assert not item2.reason,item2.reason
            path2=migrate(session,src2,target2,item2,confirmed=True)
            expected={m.version_id:str(Path(path2).joinpath(*m.path.split("/"))) for m in release.package_members}
            assert all(Path(p).is_file() for p in expected.values())
    with AcquisitionSession(layout=layout,**params) as session:
        assert not session.relocation_issues,session.relocation_issues
        assert {row['version_id']:row['file_path'] for row in digital.list_verified()}==expected
        assert len(session.pipeline.jobs())==1


def test_live_migration_tab(fixture,tmp_path,monkeypatch):
    import time
    from PySide6.QtWidgets import QApplication,QMessageBox
    from game_archive_manager.app import MainWindow
    app=QApplication.instance() or QApplication([])
    session,lib,vid,other,game=fixture
    session.digital.verify_file(vid,game)
    dest=tmp_path/'replacement';dest.mkdir()
    window=MainWindow(application_acquisition_session=session)
    connected=window.application_library_view.connected_panel
    def wait(panel):
        for _ in range(600):
            app.processEvents()
            if panel._job is None:return
            time.sleep(.02)
        pytest.fail(panel.status.text())
    try:
        connected.library_menu.populate()
        assert 'Move Game Collection...' in [a.text() for a in connected.library_menu.menu().actions()]
        assert connected.open_archive_migration()
        panel=connected.archive_migration_panel
        panel.source.setText(str(game.parent));panel.target.setText(str(dest));panel._controls()
        panel.scan.click();wait(panel)
        assert panel.table.rowCount()==1,panel.log.toPlainText()
        panel.select_all.click()
        monkeypatch.setattr(QMessageBox,'question',lambda *a,**k:QMessageBox.StandardButton.Yes)
        panel.start.click();wait(panel)
        assert session.digital.get_record(vid)['file_path']==str(dest/game.name),panel.log.toPlainText()
        assert game.exists()
    finally:
        window.close();app.processEvents()

@pytest.mark.parametrize("failure",["foreign","corrupt","retry","collision","stale","cancel","changed_after_move"])
def test_split_package_atomic_migration(tmp_path,failure):
    import time,sqlite3
    layout,library,digital,params,release=package_fixture(tmp_path,"distinct")
    dest=tmp_path/"replacement";dest.mkdir()
    with AcquisitionSession(layout=layout,**params) as session:
        session.queue_console("PS2");session.start()
        job,=_wait(session.pipeline)
        assert job.state=="complete",job.error
        session.stop_after_current()
        deadline=time.monotonic()+5
        while session.pipeline.worker_state()!="stopped" and time.monotonic()<deadline:time.sleep(.02)
        src,target,_,items=preview(session,params["destination"],dest)
        item,=items
        assert not item.reason,item.reason
        before={r["version_id"]:digital.get_record(r["version_id"]) for r in digital.list_verified()}
        source=Path(item.path)
        output=dest/item.name
        if failure=="foreign":
            output.mkdir();(output/"foreign").write_bytes(b"keep")
        elif failure=="corrupt":
            (source/"nested/b.iso").write_bytes(b"bad")
        elif failure=="retry":
            output.mkdir();(output/"a.iso").write_bytes((source/"a.iso").read_bytes())
            with pytest.raises(FileExistsError):migrate(session,src,target,item,confirmed=True)
            assert Path(migrate(session,src,target,item,confirmed=True,retry=True))==output
            assert canonical_migration_registered(digital,job)
            return
        elif failure=="collision":
            other=library.list_versions(library.create_game("Foreign","PS2"))[0]["id"]
            output.mkdir();(output/"a.iso").write_bytes(b"keep")
            digital.verify_file(other,output/"a.iso")
        elif failure=="stale":
            with sqlite3.connect(layout.library_database()) as db:
                db.execute("UPDATE digital_records SET sha256=? WHERE version_id=?",("0"*64,release.package_members[0].version_id))
            before={vid:digital.get_record(vid) for vid in before}
        elif failure=="changed_after_move":
            migrate(session,src,target,item,confirmed=True)
            saved=remembered(digital)[0]
            history={vid:len(digital.history(vid)) for vid in before}
            (output/"nested/b.iso").write_bytes(b"wrong")
            with pytest.raises(ValueError):recheck_remembered(session,saved,confirmed=True)
            assert history=={vid:len(digital.history(vid)) for vid in before}
            return
        with pytest.raises((ValueError,OSError)):
            migrate(session,src,target,item,confirmed=True,retry=True,cancelled=lambda:failure=="cancel")
        assert {vid:digital.get_record(vid) for vid in before}==before
        assert all(Path(r["file_path"]).is_file() for r in before.values())
        if failure=="foreign":assert (output/"foreign").read_bytes()==b"keep"
        if failure=="collision":assert (output/"a.iso").read_bytes()==b"keep"
