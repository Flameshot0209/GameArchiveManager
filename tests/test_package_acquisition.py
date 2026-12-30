import hashlib
import io
import shutil
import sqlite3
import zipfile
from dataclasses import replace
from pathlib import Path

import pytest
from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.library.acquisition_session import AcquisitionSession, AuthorizedRelease
from game_archive_manager.library.authorized_transport import AccessRule
from game_archive_manager.library.artwork_providers import ArtworkResolver
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.package_database import read_package_tree
from game_archive_manager.library.package_acquisition import PackageMember
from game_archive_manager.library.application_profiles import parse_application_profile,save_application_profile,profile_document
from test_application_acquisition_session import FixtureTransport,FixtureCovers,_png,_wait
from test_package_database import source_file,row,approve


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fixture(tmp_path,mode):
    root=tmp_path/"portable"; root.mkdir()
    dest=tmp_path/"archive";dest.mkdir()
    layout=ApplicationLayout.portable(root,create=True)
    library=LibraryDatabase(layout.library_database());library.initialize()
    digital=DigitalArchive(layout.library_database());digital.initialize()
    for title in ("Package A","Package B"):
        library.create_game(title,"PS2")
    source=source_file(tmp_path,[row("Synthetic Collection","PS2",covered="Package A | Package B",count="2")])
    approve(source,layout.library_database(),create=False)
    package,=read_package_tree(layout.library_database())
    contents={"a.iso":b"synthetic a"}
    if mode=="distinct":
        contents["nested/b.iso"]=b"synthetic b"
    if mode=="mismatch":
        contents["nested/b.iso"]=b"bad"
    buffer=io.BytesIO()
    with zipfile.ZipFile(buffer,"w") as z:
        for name,data in contents.items():
            z.writestr(name,data)
    members=[]
    for child in package["children"]:
        if mode=="shared" or child["title"]=="Package A":
            path="a.iso"; expected=digest(contents[path])
        else:
            path="nested/b.iso";expected=digest(b"synthetic b")
        members.append(PackageMember(child["version_id"],child["title"],"PS2","",path,expected))
    members.sort(key=lambda m:m.version_id)
    leader=members[0]
    payload=buffer.getvalue()
    release=AuthorizedRelease(leader.version_id,leader.title,"PS2","","https://fixture.invalid/allowed/package.zip",digest(payload),
        package_id=package["id"],package_name=package["name"],package_members=members)
    transport=FixtureTransport(payload)
    params=dict(destination=dest,releases=[release],access_rules=[AccessRule("fixture.invalid","/allowed/","synthetic permission")],
        artwork_resolver=ArtworkResolver([FixtureCovers()],lambda *args,**kwargs:_png()),may_use_artwork=lambda c:True,
        max_download_bytes=4096,max_extracted_bytes=4096,transport=transport)
    return layout,library,digital,params,release


@pytest.mark.parametrize("mode",["shared","distinct"])
def test_one_package_lifecycle_and_relocation(tmp_path,mode):
    layout,library,digital,params,release=fixture(tmp_path,mode)
    with AcquisitionSession(layout=layout,**params) as session:
        queued,unresolved=session.queue_console("PS2")
        assert len(queued)==1 and not unresolved
        job=queued[0]
        assert session.queue_console("PS2")[0][0].job_id==job.job_id
        session.start()
        final,=_wait(session.pipeline)
        assert final.state=="complete",final.error
        assert len(params["transport"].calls)==1
        assert set(final.receipts["artwork"]["members"])=={m.version_id for m in release.package_members}
        assert not (session.stages.staging/job.job_id/"payload.zip").exists()
        records=digital.list_verified()
        assert len(records)==2
        assert len({r["file_path"] for r in records})==(1 if mode=="shared" else 2)
        totals=digital.storage_totals()
        assert totals["versions"]==2
        assert totals["artifacts"]==(1 if mode=="shared" else 2)
        assert totals["bytes"]==sum({r["file_path"]:r["size_bytes"] for r in records}.values())
        assert all(len(digital.history(m.version_id))==1 for m in release.package_members)
    moved=tmp_path/"moved archive";shutil.move(str(params["destination"]),str(moved))
    params["destination"]=moved
    with AcquisitionSession(layout=layout,**params) as session:
        assert not session.relocation_issues,session.relocation_issues
        assert all(moved in Path(r["file_path"]).parents for r in digital.list_verified())
        assert len(session.pipeline.jobs())==1


@pytest.mark.parametrize("mode",["missing","mismatch"])
def test_package_partial_preserves_zip_and_exact_valid_members(tmp_path,mode):
    layout,library,digital,params,release=fixture(tmp_path,mode)
    with AcquisitionSession(layout=layout,**params) as session:
        queued,_=session.queue_console("PS2");job,=queued
        session.pipeline.run_next("download",session._download)
        session.pipeline.run_next("extract",session._extract)
        result,=session.pipeline.jobs()
        assert result.state=="failed" and "Package B" in result.error
        assert (session.stages.staging/job.job_id/"payload.zip").exists()
        records=digital.list_verified()
        assert [r["title"] for r in records]==["Package A"]
        session.pipeline.retry(job.job_id)
        session.pipeline.run_next("extract",session._extract)
        assert len(digital.history(records[0]["version_id"]))==1
        assert len(params["transport"].calls)==1


def test_stale_membership_and_existing_archive_fail_closed(tmp_path):
    layout,library,digital,params,release=fixture(tmp_path,"distinct")
    with AcquisitionSession(layout=layout,**params) as session:
        job,=session.queue_console("PS2")[0]
        session.pipeline.run_next("download",session._download)
        other=release.package_members[-1]
        digital.mark_imported_verified(other.version_id)
        session.pipeline.run_next("extract",session._extract)
        final,=session.pipeline.jobs()
        assert final.state=="failed" and "identity changed" in final.error
        assert len(digital.list_verified())==1
        assert (session.stages.staging/job.job_id/"payload.zip").exists()


def test_package_profile_json_and_unsafe_manifest(tmp_path):
    from dataclasses import asdict
    layout,library,digital,params,release=fixture(tmp_path,"shared")
    doc=dict(format=1,destination={"absolute":str(params["destination"])},
        releases=[asdict(release)],release_rules=[asdict(r) for r in params["access_rules"]],
        artwork=dict(enabled=[],rules=[],gametdb_index=None,launchbox_index=None,launchbox_access_verified=False),
        limits=dict(download_bytes=4096,extracted_bytes=4096))
    save_application_profile(layout,doc,None)
    assert parse_application_profile(layout,profile_document(layout)[0])["releases"]==(release,)
    with pytest.raises(ValueError):
        replace(release,expected_zip_sha256="")
    with pytest.raises(ValueError):
        replace(release.package_members[0],path="../unsafe")
    with pytest.raises(ValueError):
        replace(release,package_members=(release.package_members[0],)*2)

def test_live_package_progress_grid_and_partial_refresh(tmp_path):
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import Qt
    from game_archive_manager.library.grid_view import MasterLibraryGrid
    from game_archive_manager.library.package_acquisition import package_progress
    app=QApplication.instance() or QApplication([])
    layout,library,digital,params,release=fixture(tmp_path,"missing")
    with AcquisitionSession(layout=layout,**params) as session:
        grid=MasterLibraryGrid()
        grid.set_library(session.adapter.load())
        job,=session.queue_console("PS2")[0]
        grid.set_package_progress(package_progress(session.pipeline.jobs()))
        for i in range(grid.tree.topLevelItemCount()):
            parent=grid.tree.topLevelItem(i)
            assert parent.text(2)=="Package queued"
            assert parent.child(0).text(2)=="Package queued"
        session.pipeline.run_next("download",session._download)
        grid.set_package_progress(package_progress(session.pipeline.jobs()))
        assert grid.tree.topLevelItem(0).child(0).text(2)=="Package downloaded"
        session.pipeline.run_next("extract",session._extract)
        grid.replace_preserving_view(session.adapter.load())
        grid.set_package_progress(package_progress(session.pipeline.jobs()))
        assert grid.tree.topLevelItem(0).child(0).text(2)=="Verified"
        assert "Package needs review" in grid.tree.topLevelItem(0).child(0).toolTip(2)
        assert grid.tree.topLevelItem(1).child(0).text(2)=="Package needs review"
        grid.set_package_progress({})
        assert grid.tree.topLevelItem(0).child(0).text(2)=="Verified"
        assert grid.tree.topLevelItem(1).child(0).text(2)=="Not archived"
        grid.close()


def test_reject_duplicate_package_source_before_profile_save(tmp_path):
    from dataclasses import asdict
    layout,library,digital,params,release=fixture(tmp_path,"shared")
    duplicate=AuthorizedRelease("","Other","PS2","",release.url,release.expected_zip_sha256)
    doc=dict(format=1,destination={"absolute":str(params["destination"])},
        releases=[asdict(release),asdict(duplicate)],release_rules=[asdict(r) for r in params["access_rules"]],
        artwork=dict(enabled=[],rules=[],gametdb_index=None,launchbox_index=None,launchbox_access_verified=False),
        limits=dict(download_bytes=4096,extracted_bytes=4096))
    with pytest.raises(ValueError,match="duplicate package source"):
        save_application_profile(layout,doc,None)



def test_connected_window_refreshes_partial_registration_and_package_queue(tmp_path):
    from PySide6.QtWidgets import QApplication
    from game_archive_manager.app import MainWindow
    app=QApplication.instance() or QApplication([])
    layout,library,digital,params,release=fixture(tmp_path,"missing")
    with AcquisitionSession(layout=layout,**params) as session:
        window=MainWindow(application_acquisition_session=session)
        panel=window.application_library_view.connected_panel
        try:
            assert panel.open_pending_acquisition()
            queue=panel.pending_panel
            assert queue.table.rowCount()==1 and "Synthetic Collection (2 games)" in queue.table.item(0,0).text()
            job,=session.queue_console("PS2")[0]
            panel._poll_application_acquisition()
            assert panel.grid.tree.topLevelItem(0).child(0).text(2)=="Package queued"
            session.pipeline.run_next("download",session._download)
            panel._poll_application_acquisition()
            session.pipeline.run_next("extract",session._extract)
            panel._poll_application_acquisition()
            assert panel.grid.tree.topLevelItem(0).child(0).text(2)=="Verified"
            assert panel.grid.tree.topLevelItem(1).child(0).text(2)=="Package needs review"
            assert queue.table.rowCount()==1
            assert "Package B" in queue.table.item(0,0).toolTip()
        finally:
            window.close()
            app.processEvents()
