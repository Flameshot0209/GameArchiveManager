import hashlib
import io
import pytest
from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.library.acquisition_session import AcquisitionSession, AuthorizedRelease
from game_archive_manager.library.artwork_providers import ArtworkResolver
from game_archive_manager.library.authorized_transport import AccessRule
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.storage_reservation import CapacityReading
from test_persistent_pipeline import _zip


@pytest.fixture
def scenario(tmp_path):
    root=tmp_path/"portable"
    root.mkdir()
    layout=ApplicationLayout.portable(root,create=True)
    lib=LibraryDatabase(layout.library_database())
    lib.initialize()
    digital=DigitalArchive(layout.library_database())
    digital.initialize()
    version=lib.list_versions(lib.create_game("Alpha","PS2"))[0]["id"]
    target2=lib.list_versions(lib.create_game("Beta","PS2"))[0]["id"]
    dest=tmp_path/"archive"
    alt=tmp_path/"alternate"
    dest.mkdir()
    alt.mkdir()
    payload=_zip()
    calls=[]
    class Transport:
        def open(self,url,*,max_bytes):
            calls.append(url)
            return io.BytesIO(payload)
    args=dict(layout=layout,destination=dest,
        releases=[AuthorizedRelease(vid,title,"PS2","",f"https://fixture.invalid/allowed/{title}.zip",
                    hashlib.sha256(payload).hexdigest()) for vid,title in ((version,"Alpha"),(target2,"Beta"))],
        access_rules=[AccessRule("fixture.invalid","/allowed/","synthetic")],
        artwork_resolver=ArtworkResolver([],lambda *a,**k:None),may_use_artwork=lambda _:False,
        max_download_bytes=4096,max_extracted_bytes=4096,transport=Transport())
    return args,alt,digital,version,target2,calls,payload


def test_waiting_reroute_restarts_on_new_output_and_survives_restart(scenario):
    args,alt,digital,version,target2,calls,payload=scenario
    with AcquisitionSession(**args) as session:
        job=session.queue_console("PS2")[0][0]
        assert job.version_id==version
        session.pipeline.run_next("download",session._download)
        stage=session.stages.staging
        root=session.destination
        cap=session.stages.capacity
        cap.sample=lambda path:("old" if path==root else "other",CapacityReading(1,1) if path==root else CapacityReading(2**30,2**30))
        session.pipeline.run_next("extract",session._extract)
        assert "Waiting for output space" in session.pipeline.jobs()[0].error
        part=root/job.job_id/".gam-payload.part"
        part.write_bytes(b"interrupted synthetic")
        review=session.preview_alternate(job.job_id,alt)
        assert review.bytes_required>0
        with pytest.raises(PermissionError):
            session.confirm_alternate(review)
        assert part.exists() and session.pipeline.jobs()[0].request.get("alternate_output") is None
        session.confirm_alternate(review,confirmed=True)
        assert not part.exists()
        assert (stage/job.job_id/"payload.zip").read_bytes()==payload
        assert session.queue_console("PS2")[0][0].job_id==job.job_id
    with AcquisitionSession(**args) as session:
        assert session.pipeline.run_next("extract",session._extract)
        assert session.pipeline.jobs()[0].stage=="artwork",session.pipeline.jobs()[0].error
        assert digital.get_record(version)["file_path"]==str(alt/job.job_id/"generated.iso")
        assert len(calls)==1 and not (stage/job.job_id/"payload.zip").exists()
        assert session.pipeline.run_next("download",session._download)
        assert session.pipeline.run_next("extract",session._extract)
        assert digital.get_record(target2)["file_path"].startswith(str(root))
        assert len(calls)==2


def test_reroute_rejects_insufficient_target_and_old_unknown_file(scenario):
    args,alt,digital,version,target2,calls,payload=scenario
    with AcquisitionSession(**args) as session:
        job=session.queue_console("PS2")[0][0]
        session.pipeline.run_next("download",session._download)
        session.stages.capacity.sample=lambda p:("one",CapacityReading(1,1))
        with pytest.raises(ValueError,match="insufficient"):
            session.preview_alternate(job.job_id,alt)
        session.pipeline.run_next("extract",session._extract)
        unknown=session.destination/job.job_id/"unknown.iso"
        unknown.write_bytes(b"unrelated")
        session.stages.capacity.sample=lambda p:("one",CapacityReading(2**30,2**30))
        with pytest.raises(ValueError,match="unfamiliar"):
            session.preview_alternate(job.job_id,alt)
        assert unknown.read_bytes()==b"unrelated"
        assert not list(alt.iterdir())

def test_queue_reroute_approval_is_atomic_and_stale_refused(scenario):
    args,alt,digital,version,target2,calls,payload=scenario
    with AcquisitionSession(**args) as session:
        jobs=session.queue_console("PS2")[0]
        for job in jobs:
            assert session.pipeline.run_next("download",session._download)
        ids=tuple(j.job_id for j in jobs)
        preview=session.preview_alternate_queue(ids,alt)
        session.pipeline.run_next("extract",session._extract)
        with pytest.raises(ValueError):
            session.confirm_alternate_queue(preview,confirmed=True)
        assert all("alternate_output" not in j.request for j in session.pipeline.jobs())
        assert not list(alt.iterdir())


def test_confirmed_queue_reroute_preserves_all_downloads(scenario):
    args,alt,digital,version,target2,calls,payload=scenario
    with AcquisitionSession(**args) as session:
        jobs=session.queue_console("PS2")[0]
        for job in jobs:
            session.pipeline.run_next("download",session._download)
        preview=session.preview_alternate_queue(tuple(j.job_id for j in jobs),alt)
        session.confirm_alternate_queue(preview,confirmed=True)
        assert all("alternate_output" in j.request for j in session.pipeline.jobs())
    with AcquisitionSession(**args) as session:
        for job in jobs:
            assert session.pipeline.run_next("extract",session._extract)
        assert all(j.stage=="artwork" for j in session.pipeline.jobs()),session.pipeline.jobs()
        assert all(digital.get_record(j.version_id)["file_path"].startswith(str(alt)) for j in jobs)
        assert len(calls)==2

def test_alternate_marker_change_blocks_dispatch_and_preserves_zip(scenario):
    import json
    args,alt,digital,version,target2,calls,payload=scenario
    with AcquisitionSession(**args) as session:
        job=session.queue_console("PS2")[0][0]
        session.pipeline.run_next("download",session._download)
        review=session.preview_alternate(job.job_id,alt)
        session.confirm_alternate(review,confirmed=True)
        stage=session.stages.staging
    marker=next(alt.glob(".gam-destination-*.json"))
    data=json.loads(marker.read_text(encoding="utf8"))
    data["destination_id"]="1"*32
    marker.write_text(json.dumps(data),encoding="utf8")
    with AcquisitionSession(**args) as session:
        session.pipeline.run_next("extract",session._extract)
        failed=session.pipeline.jobs()[0]
        assert failed.state=="failed" and "identity changed" in failed.error
        assert not (alt/job.job_id).exists()
        assert (stage/job.job_id/"payload.zip").read_bytes()==payload
        assert digital.get_record(version) is None


def test_alternate_output_control_requires_real_confirmation(scenario,monkeypatch):
    from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox
    from game_archive_manager.library.application_acquisition_panel import ApplicationAcquisitionPanel
    app=QApplication.instance() or QApplication([])
    args,alt,digital,version,target2,calls,payload=scenario
    with AcquisitionSession(**args) as session:
        job=session.queue_console("PS2")[0][0]
        session.pipeline.run_next("download",session._download)
        panel=ApplicationAcquisitionPanel(session)
        panel.table.selectRow(0)
        assert panel.alternate.isEnabled()
        monkeypatch.setattr(QFileDialog,"getExistingDirectory",lambda *a:str(alt))
        monkeypatch.setattr(QMessageBox,"question",lambda *a:QMessageBox.StandardButton.No)
        panel._alternate()
        assert "alternate_output" not in session.pipeline.jobs()[0].request
        monkeypatch.setattr(QMessageBox,"question",lambda *a:QMessageBox.StandardButton.Yes)
        panel._alternate()
        assert "alternate_output" in session.pipeline.jobs()[0].request
        assert "restart from zero" in panel.status.text()
        panel.close()
