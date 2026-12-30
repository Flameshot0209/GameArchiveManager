import json
import threading
from types import SimpleNamespace

import pytest

from game_archive_manager.library.persistent_pipeline import PersistentPipeline
from game_archive_manager.library.pipeline_archive import ArchiveStages, DigitalRegistration
from game_archive_manager.library.runtime_capacity import RuntimeCapacityGate, CapacityWait, DEFAULT_OVERHEAD
from game_archive_manager.library.storage_reservation import CapacityReading
from test_persistent_pipeline import setup


def test_modes_persist_legacy_pause_and_warning(tmp_path):
    path = tmp_path / "queue.sqlite"
    control = path.with_suffix(".sqlite.stage-control.json")
    control.write_text(json.dumps({"format":1, "paused":["artwork"]}), encoding="ascii")
    with PersistentPipeline(path) as pipeline:
        assert pipeline.scheduling_mode == "parallel"
        with pytest.raises(PermissionError):
            pipeline.configure_scheduling("parallel", shared_volume=True)
        pipeline.configure_scheduling("auto", shared_volume=True)
        assert pipeline.resolve_scheduling(True) == "synchronized"
        assert pipeline.resolve_scheduling(False) == "parallel"
        pipeline.set_stage_paused("artwork", False)
    with PersistentPipeline(path) as pipeline:
        assert pipeline.scheduling_mode == "auto" and not pipeline.paused_stages()
        assert pipeline.resolve_scheduling(True) == "synchronized"
        pipeline.configure_scheduling("parallel", shared_volume=True, confirmed=True)
    with PersistentPipeline(path) as pipeline:
        assert pipeline.scheduling_mode == "parallel"


def test_sync_waits_for_extraction_cleanup_but_not_artwork(tmp_path):
    with PersistentPipeline(tmp_path/"queue.sqlite") as pipeline:
        first=pipeline.enqueue("first",{"title":"Alpha"})
        second=pipeline.enqueue("second",{"title":"Beta"})
        pipeline.configure_scheduling("synchronized",shared_volume=True)
        assert pipeline.run_next("download",lambda j:{"download":j.job_id})
        assert not pipeline.run_next("download",lambda j:pytest.fail("extraction outstanding"))
        def failure(job):
            raise RuntimeError("synthetic failed extraction")
        pipeline.run_next("extract",failure)
        assert not pipeline.run_next("download",lambda j:pytest.fail("failed extraction outstanding"))
        pipeline.retry(first.job_id)
        assert pipeline.run_next("extract",lambda j:{"extract":j.job_id})
        pipeline.set_stage_paused("artwork",True)
        assert pipeline.run_next("download",lambda j:{"download":j.job_id})
        assert pipeline.jobs()[1].stage=="extract"


def test_parallel_can_download_during_extraction(tmp_path):
    with PersistentPipeline(tmp_path/"queue.sqlite") as pipeline:
        pipeline.enqueue("first",{"title":"Alpha"})
        pipeline.enqueue("second",{"title":"Beta"})
        pipeline.configure_scheduling("parallel",shared_volume=True,confirmed=True)
        pipeline.run_next("download",lambda j:{"download":j.job_id})
        started,release=threading.Event(),threading.Event()
        def extract(job):
            started.set()
            assert release.wait(3)
            return {"extract":job.job_id}
        worker=threading.Thread(target=pipeline.run_next,args=("extract",extract))
        worker.start()
        try:
            assert started.wait(3)
            assert pipeline.run_next("download",lambda j:{"download":j.job_id})
            with pytest.raises(RuntimeError):
                pipeline.configure_scheduling("auto",shared_volume=True)
        finally:
            release.set()
            worker.join(5)
        assert not worker.is_alive()


def test_shared_sync_space_math_and_unknown_bounds(setup):
    digital,version,staging,destination=setup
    free=[DEFAULT_OVERHEAD+459]
    gate=RuntimeCapacityGate(floor=0,sample=lambda p:("one",CapacityReading(free[0],free[0])))
    stages=ArchiveStages(staging_root=staging,destination_root=destination,open_source=lambda _:None,
        register=DigitalRegistration(digital),max_download_bytes=300,max_extracted_bytes=500,capacity=gate)
    stages.synchronized_shared=True
    job=SimpleNamespace(request={"expected_extracted_bytes":200})
    assert gate.shared_volume(staging,destination)
    with pytest.raises(CapacityWait):
        with stages.download_reservation(job,200):pass
    free[0]+=1
    with stages.download_reservation(job,200):pass
    assert stages.output_overhead(200,0)==60
    with pytest.raises(CapacityWait):
        with stages.download_reservation(SimpleNamespace(request={}),200):pass
    free[0]=DEFAULT_OVERHEAD+950
    with stages.download_reservation(SimpleNamespace(request={}),0):pass
    stages.synchronized_shared=False
    free[0]=DEFAULT_OVERHEAD+200
    with stages.download_reservation(job,200):pass


def test_sync_reopen_blocks_next_download_before_extraction(tmp_path):
    path=tmp_path/"queue.sqlite"
    with PersistentPipeline(path) as p:
        p.configure_scheduling("synchronized",shared_volume=True)
        p.enqueue("first",{"title":"A"})
        p.enqueue("second",{"title":"B"})
        p.run_next("download",lambda j:{"download":j.job_id})
    with PersistentPipeline(path) as p:
        assert not p.run_next("download",lambda j:pytest.fail("unprocessed archive"))
        assert p.run_next("extract",lambda j:{"extract":j.job_id})
        assert p.run_next("download",lambda j:{"download":j.job_id})

def test_application_ui_auto_shared_and_real_pipeline(tmp_path,monkeypatch):
    import hashlib, io
    from PySide6.QtWidgets import QApplication, QInputDialog
    from game_archive_manager.core.application_layout import ApplicationLayout
    from game_archive_manager.library.database import LibraryDatabase
    from game_archive_manager.library.digital import DigitalArchive
    from game_archive_manager.library.acquisition_session import AcquisitionSession, AuthorizedRelease
    from game_archive_manager.library.application_acquisition_panel import ApplicationAcquisitionPanel
    from game_archive_manager.library.artwork_providers import ArtworkResolver
    from game_archive_manager.library.authorized_transport import AccessRule
    from test_persistent_pipeline import _zip
    from time import monotonic,sleep
    app=QApplication.instance() or QApplication([])
    root=tmp_path/"portable"
    root.mkdir()
    layout=ApplicationLayout.portable(root,create=True)
    library=LibraryDatabase(layout.library_database())
    library.initialize()
    digital=DigitalArchive(layout.library_database())
    digital.initialize()
    a=library.list_versions(library.create_game("Alpha","PS2"))[0]["id"]
    b=library.list_versions(library.create_game("Beta","PS2"))[0]["id"]
    destination=tmp_path/"archive"
    destination.mkdir()
    payload=_zip()
    calls=[]
    class Transport:
        def open(self,url,*,max_bytes):
            if calls:
                assert digital.get_record(a)["origin"]=="application"
            calls.append(url)
            stream=io.BytesIO(payload)
            stream.length=len(payload)
            return stream
    rules=[AccessRule("fixture.invalid","/allowed/","Synthetic")]
    releases=[AuthorizedRelease(vid,title,"PS2","",f"https://fixture.invalid/allowed/{title}.zip",
                    hashlib.sha256(payload).hexdigest(),expected_extracted_bytes=100)
              for vid,title in ((a,"Alpha"),(b,"Beta"))]
    args=dict(layout=layout,destination=destination,releases=releases,access_rules=rules,
              artwork_resolver=ArtworkResolver([],lambda *a,**k:None),may_use_artwork=lambda _:False,
              max_download_bytes=4096,max_extracted_bytes=4096,transport=Transport())
    with AcquisitionSession(**args) as session:
        panel=ApplicationAcquisitionPanel(session)
        monkeypatch.setattr(QInputDialog,"getItem",lambda *args:("Automatic",True))
        panel._scheduling()
        assert session.pipeline.scheduling_mode=="auto"
        assert panel.scheduling.text()=="Scheduling: Auto..."
        session.pipeline.set_stage_paused("artwork",True)
        session.queue_console("PS2")
        session.start()
        deadline=monotonic()+8
        while monotonic()<deadline and not all(job.stage=="artwork" for job in session.pipeline.jobs()):
            sleep(.02)
        assert session.stages.synchronized_shared
        assert all(job.stage=="artwork" for job in session.pipeline.jobs()),session.pipeline.jobs()
        assert len(calls)==2
        assert not list(layout.directory("staging").rglob("payload.zip"))
        panel.close()
    with AcquisitionSession(**args) as reopened:
        assert reopened.pipeline.scheduling_mode=="auto"
        assert reopened.pipeline.paused_stages()==("artwork",)
