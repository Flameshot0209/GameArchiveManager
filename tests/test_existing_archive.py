import hashlib
from pathlib import Path
import pytest

from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.library.acquisition_session import AcquisitionSession
from game_archive_manager.library.artwork_providers import ArtworkResolver
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.existing_archive import discover,associate,remembered,recheck_remembered,resolve_recorded_path
from game_archive_manager.library.drive_identity import ArchiveLocation

pytestmark=pytest.mark.skipif(__import__("sys").platform!="win32",reason="Native Windows archive fixture")


@pytest.fixture
def fixture(tmp_path):
    app=tmp_path/"portable";app.mkdir()
    archive=tmp_path/"archive";archive.mkdir()
    layout=ApplicationLayout.portable(app,create=True)
    lib=LibraryDatabase(layout.library_database());lib.initialize()
    digital=DigitalArchive(layout.library_database());digital.initialize()
    vid=lib.list_versions(lib.create_game("Synthetic Adventure","PS2"))[0]["id"]
    other=lib.list_versions(lib.create_game("Other Game","PS2"))[0]["id"]
    game=archive/"Synthetic Adventure.iso";game.write_bytes(b"synthetic complete archive")
    data=dict(layout=layout,destination=None,releases=[],access_rules=[],artwork_resolver=ArtworkResolver([],lambda *a,**k:None),
              may_use_artwork=lambda c:False,max_download_bytes=4096,max_extracted_bytes=4096)
    with AcquisitionSession(**data) as session:
        yield session,lib,vid,other,game


def candidates(session,game):
    result=discover(session,game.parent,"PS2",confirmed=True)
    assert result.inventory.reviewable,result.inventory.issues
    item,=result.review.items
    suggestion,=item.match.suggestions
    return result,item.match.archive,suggestion.target


def test_imported_upgrade_native_hash_and_recheck(fixture):
    session,lib,vid,other,game=fixture
    session.digital.mark_imported_verified(vid)
    result,candidate,target=candidates(session,game)
    expected=hashlib.sha256(game.read_bytes()).hexdigest()
    assert associate(session,result,candidate,target,reason="Owner confirms complete synthetic game",expected_sha256=expected,confirmed=True)==(vid,)
    data=session.digital.get_record(vid)
    assert data["origin"]=="application" and data["sha256"]==expected and data["hash_matched"]==1
    assert len(session.digital.history(vid))==2
    saved,=remembered(session.digital)
    assert saved["relative_path"].endswith(game.name) and saved["sha256"]==expected
    assert recheck_remembered(session,saved,confirmed=True)==(str(game),1)
    assert len(session.digital.history(vid))==3 and game.read_bytes()==b"synthetic complete archive"
    from game_archive_manager.library.library_preservation_details import read_library_preservation_details
    details=read_library_preservation_details(session.layout.library_database(),target.game_id,vid)
    assert "Remembered volume GUID" in details.overview and "Owner confirms complete synthetic game" in details.overview
    with pytest.raises(ValueError):
        associate(session,result,candidate,target,reason="Duplicate",confirmed=True)
    with pytest.raises(ValueError):
        session.digital.verify_file(vid,game)
    assert session.digital.get_record(other) is None


@pytest.mark.parametrize("mode",["changed","bad_hash","cancel","not_confirmed","foreign_target","busy"])
def test_refuses_unsafe_associations(fixture,mode):
    session,lib,vid,other,game=fixture
    result,candidate,target=candidates(session,game)
    args=dict(reason="Synthetic evidence",confirmed=True)
    if mode=="changed":game.write_bytes(b"changed")
    elif mode=="bad_hash":args["expected_sha256"]="0"*64
    elif mode=="cancel":args["cancelled"]=lambda:True
    elif mode=="not_confirmed":args["confirmed"]=False
    elif mode=="foreign_target":
        from dataclasses import replace
        target=replace(target,target_id=other)
    if mode=="busy":
        with session.archive_review_operation():
            with pytest.raises(RuntimeError):
                associate(session,result,candidate,target,**args)
            with pytest.raises(RuntimeError):
                session.queue_console("PS2")
    else:
        with pytest.raises((ValueError,PermissionError)):
            associate(session,result,candidate,target,**args)
    assert session.digital.get_record(vid) is None
    assert not remembered(session.digital)


def test_duplicate_physical_path_cannot_link_to_another_game(fixture):
    session,lib,vid,other,game=fixture
    result,candidate,target=candidates(session,game)
    associate(session,result,candidate,target,reason="Confirmed",confirmed=True)
    manual=next(t for t in result.review.manual_targets if t.target_id==other)
    with pytest.raises(ValueError,match="another version"):
        associate(session,result,candidate,manual,reason="Incorrect duplicate",confirmed=True)
    saved,=remembered(session.digital)
    assert saved["version_id"]==vid and session.digital.get_record(other) is None
    game.write_bytes(b"corrupted!")
    with pytest.raises(ValueError):
        recheck_remembered(session,saved,confirmed=True)
    assert session.digital.get_record(vid)["sha256"]==saved["sha256"]


def test_package_existing_compilation_exact_catalog(tmp_path):
    from test_package_acquisition import fixture as package_fixture
    layout,lib,digital,params,release=package_fixture(tmp_path,"shared")
    game=params["destination"]/"Synthetic Collection.iso"
    game.write_bytes(b"synthetic a")
    with AcquisitionSession(layout=layout,**params) as session:
        result,candidate,target=candidates(session,game)
        assert target.kind=="package"
        assert len(associate(session,result,candidate,target,reason="Exact confirmed compilation",confirmed=True))==2
        assert len(remembered(digital))==2 and digital.storage_totals()["artifacts"]==1
        assert all(r["hash_matched"]==1 for r in digital.list_verified())


def test_saved_volume_reused_letter_refused():
    volume="01234567-89ab-4cde-8012-3456789abcde"
    class Fake:
        def mount_paths(self,uri):return ("D:\\",)
        def root_volume_name(self,root):return "01234567-89ab-4cde-8012-3456789abcf0"
    with pytest.raises(ValueError):
        resolve_recorded_path(ArchiveLocation(volume,"Games\\Synthetic.iso"),api=Fake())


def test_application_existing_archive_tab(fixture,monkeypatch):
    from PySide6.QtWidgets import QApplication,QMessageBox
    from PySide6.QtTest import QTest
    from game_archive_manager.app import MainWindow
    app=QApplication.instance() or QApplication([])
    session,lib,vid,other,game=fixture
    window=MainWindow(application_acquisition_session=session)
    panel=window.application_library_view.connected_panel
    def wait(tool):
        import time
        for i in range(400):
            app.processEvents()
            if tool._job is None:return
            time.sleep(.02)
        pytest.fail(f"Archive worker did not finish: {tool.status.text()} / {tool._job.isRunning()} / {tool._job.error}")
    try:
        assert panel.open_existing_archive()
        tool=panel.existing_archive_panel
        tool.folder.setText(str(game.parent))
        tool._scan();wait(tool)
        assert tool.table.rowCount()==1,tool.status.text()
        tool.table.selectRow(0)
        assert tool.target.count()==2
        tool.target.setCurrentIndex(1);tool.reason.setText("Complete synthetic archive")
        monkeypatch.setattr(QMessageBox,"question",lambda *a,**k:QMessageBox.StandardButton.Yes)
        tool.link.click();wait(tool)
        assert session.digital.get_record(vid) is not None,tool.status.text()
        rows=[panel.grid.tree.topLevelItem(i) for i in range(panel.grid.tree.topLevelItemCount())]
        chosen=next(r for r in rows if r.text(0)=="Synthetic Adventure")
        assert chosen.child(0).text(2)=="Verified"
        assert tool._mode=="saved"
    finally:
        window.close();app.processEvents()
