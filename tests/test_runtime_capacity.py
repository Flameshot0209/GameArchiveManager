import errno
import hashlib
import io
from pathlib import Path

import pytest

from game_archive_manager.library.runtime_capacity import RuntimeCapacityGate, CapacityWait
from game_archive_manager.library.storage_reservation import CapacityReading
from game_archive_manager.library.persistent_pipeline import PersistentPipeline
from game_archive_manager.library.pipeline_archive import ArchiveStages, DigitalRegistration
from game_archive_manager.library.application_acquisition_panel import ApplicationAcquisitionPanel
from test_persistent_pipeline import setup, _zip


def test_shared_volume_claims_and_independent_volume(tmp_path):
    free = {"same":100, "other":100}
    def sample(path):
        volume = "other" if path.name=="other" else "same"
        return volume, CapacityReading(free[volume],free[volume])
    gate=RuntimeCapacityGate(floor=10,sample=sample)
    output=io.BytesIO()
    with gate.reserve(tmp_path/"download", "download", 60, overhead=0) as download:
        with pytest.raises(CapacityWait, match="output space"):
            with gate.reserve(tmp_path/"extract", "extract", 31, overhead=0):
                pass
        with gate.reserve(tmp_path/"other", "extract", 90, overhead=0):
            pass
        download.write(output,b"x"*30)
        free["same"]=70
        with gate.reserve(tmp_path/"extract", "extract", 30, overhead=0) as extract:
            extract.write(io.BytesIO(),b"y"*30)
            free["same"]=40
        download.write(output,b"x"*30)
        free["same"]=10
        with pytest.raises(CapacityWait):
            download.write(output,b"x")
    assert len(output.getvalue())==60


def test_changed_volume_blocks_write(tmp_path):
    volume=["one"]
    gate=RuntimeCapacityGate(floor=0,sample=lambda _: (volume[0],CapacityReading(100,100)))
    stream=io.BytesIO()
    with gate.reserve(tmp_path,"download",10,overhead=0) as claim:
        volume[0]="other"
        with pytest.raises(ValueError,match="changed"):
            claim.write(stream,b"anything")
    assert stream.getvalue()==b""


def test_waiting_persists_fitting_job_proceeds_and_reopen_retries(tmp_path):
    path=tmp_path/"queue.sqlite"
    with PersistentPipeline(path) as pipeline:
        first=pipeline.enqueue("first",{"title":"Alpha"})
        second=pipeline.enqueue("second",{"title":"Beta"})
        def download(job):
            if job.job_id==first.job_id:
                raise CapacityWait("download","synthetic insufficient")
            return {"downloaded":True}
        assert pipeline.run_next("download",download)
        job=pipeline.jobs()[0]
        assert job.state=="pending" and job.stage=="download"
        assert ApplicationAcquisitionPanel._stage_label(job,"download")=="Waiting for download space"
        assert pipeline.run_next("download",download)
        assert pipeline.jobs()[1].stage=="extract"
        assert not pipeline.run_next("download",lambda _:pytest.fail("waiting job retried without cooldown"))
        assert pipeline.run_next("extract",lambda _:{"extracted":True})
    with PersistentPipeline(path) as reopened:
        assert reopened.jobs()[0].state=="pending" and "Waiting" in reopened.jobs()[0].error
        assert reopened.run_next("download",lambda _:{"downloaded":True})
        assert reopened.jobs()[0].stage=="extract" and reopened.jobs()[0].error is None
        assert reopened.jobs()[1].stage=="artwork"


def test_output_space_wait_preserves_zip_and_reopens_without_redownload(tmp_path,setup):
    digital,version,staging,destination=setup
    payload=_zip(payload=b"synthetic archive contents"*30)
    avail={"download":10*1024**2,"extract":1024**2}
    def sample(path):
        role="download" if path==staging else "extract"
        return role,CapacityReading(avail[role],avail[role])
    count=[]
    def source(job):
        count.append(job.job_id)
        stream=io.BytesIO(payload)
        stream.length=len(payload)
        return stream
    gate=RuntimeCapacityGate(floor=0,sample=sample)
    stages=ArchiveStages(staging_root=staging,destination_root=destination,open_source=source,
                        register=DigitalRegistration(digital),max_download_bytes=4096,
                        max_extracted_bytes=4096,capacity=gate)
    path=tmp_path/"queue.sqlite"
    with PersistentPipeline(path) as pipeline:
        job=pipeline.enqueue(version,{"expected_zip_sha256":hashlib.sha256(payload).hexdigest()})
        assert pipeline.run_next("download",stages.download)
        assert pipeline.run_next("extract",stages.extract)
        waiting=pipeline.jobs()[0]
        assert waiting.state=="pending" and waiting.stage=="extract"
        assert ApplicationAcquisitionPanel._stage_label(waiting,"extract")=="Waiting for output space"
        assert (staging/job.job_id/"payload.zip").read_bytes()==payload
        assert digital.get_record(version) is None
        assert not (destination/job.job_id/"generated.iso").exists()
    avail["extract"]=10*1024**2
    with PersistentPipeline(path) as reopened:
        assert reopened.run_next("extract",stages.extract)
        assert reopened.jobs()[0].stage=="artwork"
        assert not (staging/job.job_id/"payload.zip").exists()
        assert digital.get_record(version)["origin"]=="application"
        assert count==[job.job_id]


def test_native_capacity_observation_uses_exact_synthetic_root(tmp_path):
    gate=RuntimeCapacityGate(floor=0)
    output=tmp_path/"fixture.bin"
    with gate.reserve(tmp_path,"download",4,overhead=0) as claim:
        with output.open("xb",buffering=0) as handle:
            claim.write(handle,b"test")
    assert output.read_bytes()==b"test"


def test_enospc_is_waiting_not_failed(tmp_path):
    with PersistentPipeline(tmp_path/"queue.sqlite") as pipeline:
        pipeline.enqueue("fixture",{"source":"synthetic"})
        def full(job):
            raise OSError(errno.ENOSPC,"synthetic full disk")
        assert pipeline.run_next("download",full)
        job=pipeline.jobs()[0]
        assert job.state=="pending" and "Waiting for download space" in job.error
