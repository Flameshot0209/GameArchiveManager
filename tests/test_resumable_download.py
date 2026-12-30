import hashlib
import io
import json
from email.message import Message
import pytest

from game_archive_manager.library.authorized_transport import AccessRule, AuthorizedHTTPS, ResumeUnavailable
from game_archive_manager.library.pipeline_archive import ArchiveStages, DigitalRegistration
from game_archive_manager.library.persistent_pipeline import PersistentPipeline
from test_persistent_pipeline import setup, _zip

URL="https://fixture.invalid/allowed/game.zip"
TAG='"representation-one"'


class Response(io.BytesIO):
    def __init__(self, data, *, total, tag=TAG, offset=0, status=200, fail=False, url=URL):
        super().__init__(data)
        self.headers=Message()
        self.headers["Content-Length"]=str(len(data))
        self.headers["ETag"]=tag
        if status==206:
            self.headers["Content-Range"]=f"bytes {offset}-{total-1}/{total}"
        self.status=status
        self.url=url
        self.fail=fail
        self.calls=0
    def read(self,size=-1):
        self.calls+=1
        if self.fail and self.calls>1:
            raise OSError("synthetic network interruption")
        return super().read(min(32,size) if self.fail else size)
    def geturl(self):
        return self.url


class Origin:
    def __init__(self,payload,mode="resume"):
        self.payload=payload
        self.mode=mode
        self.requests=[]
    def open(self,request,*,timeout):
        self.requests.append(request)
        if request.has_header("Range"):
            offset=int(request.get_header("Range").split("=")[1][:-1])
            assert request.get_header("If-range")==TAG
            if self.mode=="ignored":
                return Response(self.payload,total=len(self.payload))
            return Response(self.payload[offset:],total=len(self.payload),offset=offset,
                            status=206,tag='"changed"' if self.mode=="changed" else TAG)
        return Response(self.payload,total=len(self.payload),fail=len(self.requests)==1)


def _stages(setup,origin):
    digital,version,staging,destination=setup
    transport=AuthorizedHTTPS([AccessRule("fixture.invalid","/allowed/","synthetic permission")],opener=origin)
    return ArchiveStages(staging_root=staging,destination_root=destination,
        open_source=lambda job:transport.open(URL,max_bytes=4096),
        resume_source=lambda job,**kw:transport.open_range(URL,max_bytes=4096,**kw),
        register=DigitalRegistration(digital),max_download_bytes=4096,max_extracted_bytes=4096)


@pytest.mark.parametrize("mode",["resume","ignored","changed","tampered","stale"])
def test_verified_prefix_recovery_and_unsafe_rejection(tmp_path,setup,mode):
    digital,version,staging,destination=setup
    payload=_zip()
    origin=Origin(payload,mode)
    path=tmp_path/"queue.sqlite"
    stages=_stages(setup,origin)
    request={"url":URL,"expected_zip_sha256":hashlib.sha256(payload).hexdigest()}
    with PersistentPipeline(path) as pipeline:
        job=pipeline.enqueue(version,request)
        pipeline.run_next("download",stages.download)
        assert pipeline.jobs()[0].state=="failed"
    folder=staging/job.job_id
    part=folder/"payload.zip.part"
    checkpoint=folder/".gam-resume.json"
    saved=json.loads(checkpoint.read_text(encoding="utf8"))
    assert part.read_bytes()==payload[:32] and saved["offset"]==32
    if mode=="tampered":
        part.write_bytes(b"x"*32)
    elif mode=="stale":
        saved["binding"]="0"*64
        checkpoint.write_text(json.dumps(saved),encoding="utf8")
    elif mode=="resume":
        # Simulate a crash after more bytes were written but before checkpoint.
        with part.open("ab") as out:
            out.write(b"unrecorded tail")
    before=part.read_bytes()
    with PersistentPipeline(path) as reopened:
        reopened.retry(job.job_id)
        reopened.run_next("download",_stages(setup,origin).download)
        result=reopened.jobs()[0]
        if mode in ("changed","tampered","stale"):
            assert result.state=="failed" and result.stage=="download"
            assert part.read_bytes()==before and checkpoint.exists()
            assert not (folder/"payload.zip").exists()
            assert len(origin.requests)==(2 if mode=="changed" else 1)
            return
        assert result.stage=="extract",result.error
        assert (folder/"payload.zip").read_bytes()==payload
        assert not part.exists() and not checkpoint.exists()
        assert len(origin.requests)==(3 if mode=="ignored" else 2)
        assert origin.requests[1].get_header("Range")=="bytes=32-"
        reopened.run_next("extract",stages.extract)
        assert reopened.jobs()[0].stage=="artwork"
        assert not (folder/"payload.zip").exists()


def test_transport_rejects_foreign_url_weak_or_invalid_range():
    origin=Origin(b"a"*100)
    transport=AuthorizedHTTPS([AccessRule("fixture.invalid","/allowed/","synthetic")],opener=origin)
    for url,offset,total,etag in ((URL,0,100,TAG),(URL,10,100,'W/"x"'),
                                  (URL,100,100,TAG),("https://foreign.invalid/game",10,100,TAG)):
        with pytest.raises(ValueError):
            transport.open_range(url,max_bytes=100,offset=offset,total=total,etag=etag)
    assert not origin.requests


def test_overlong_origin_cannot_checkpoint_full_prefix(tmp_path,setup):
    digital,version,staging,destination=setup
    payload=_zip()
    class Bad(io.BytesIO):
        length=len(payload)
        etag=TAG
        def read(self, size=-1):
            return super().read(min(len(payload), size))
    stages=ArchiveStages(staging_root=staging,destination_root=destination,
        open_source=lambda job:Bad(payload+b"extra"),
        resume_source=lambda *a,**k:pytest.fail("unexpected resume"),
        register=DigitalRegistration(digital),max_download_bytes=4096,max_extracted_bytes=4096)
    with PersistentPipeline(tmp_path/"q.sqlite") as pipe:
        job=pipe.enqueue(version,{"url":URL})
        pipe.run_next("download",stages.download)
        assert pipe.jobs()[0].state=="failed"
        assert not (staging/job.job_id/".gam-resume.json").exists()
        assert not (staging/job.job_id/"payload.zip").exists()

def test_completed_checkpoint_recovers_receipt_without_network(tmp_path,setup,monkeypatch):
    import game_archive_manager.library.pipeline_archive as archive
    digital,version,staging,destination=setup
    payload=_zip()
    origin=Origin(payload)
    origin.requests.append(None)  # start with a successful full response
    stages=_stages(setup,origin)
    original=archive._write
    def interrupted(path,value):
        if path.name==".gam-download.json":
            raise OSError("synthetic receipt interruption")
        return original(path,value)
    monkeypatch.setattr(archive,"_write",interrupted)
    with PersistentPipeline(tmp_path/"queue.sqlite") as pipe:
        job=pipe.enqueue(version,{"url":URL,"expected_zip_sha256":hashlib.sha256(payload).hexdigest()})
        pipe.run_next("download",stages.download)
        assert pipe.jobs()[0].state=="failed"
        checkpoint=staging/job.job_id/".gam-resume.json"
        assert json.loads(checkpoint.read_text(encoding="utf8"))["offset"]==len(payload)
        monkeypatch.setattr(archive,"_write",original)
        pipe.retry(job.job_id)
        pipe.run_next("download",stages.download)
        assert pipe.jobs()[0].stage=="extract"
        assert len(origin.requests)==2 and not checkpoint.exists()


def test_application_session_retries_same_authorized_representation(tmp_path):
    from game_archive_manager.core.application_layout import ApplicationLayout
    from game_archive_manager.library.acquisition_session import AcquisitionSession, AuthorizedRelease
    from game_archive_manager.library.database import LibraryDatabase
    from game_archive_manager.library.digital import DigitalArchive
    from game_archive_manager.library.artwork_providers import ArtworkResolver
    root=tmp_path/"portable"
    root.mkdir()
    layout=ApplicationLayout.portable(root,create=True)
    lib=LibraryDatabase(layout.library_database())
    lib.initialize()
    DigitalArchive(layout.library_database()).initialize()
    version=lib.list_versions(lib.create_game("Synthetic","PS2"))[0]["id"]
    dest=tmp_path/"destination"
    dest.mkdir()
    payload=_zip()
    rules=[AccessRule("fixture.invalid","/allowed/","synthetic permission")]
    origin=Origin(payload)
    transport=AuthorizedHTTPS(rules,opener=origin)
    args=dict(layout=layout,destination=dest,
        releases=[AuthorizedRelease(version,"Synthetic","PS2","",URL,hashlib.sha256(payload).hexdigest())],
        access_rules=rules,artwork_resolver=ArtworkResolver([],lambda *a,**k:None),
        may_use_artwork=lambda _:False,max_download_bytes=4096,max_extracted_bytes=4096,transport=transport)
    with AcquisitionSession(**args) as session:
        job=session.queue_console("PS2")[0][0]
        session.pipeline.run_next("download",session._download)
        assert session.pipeline.jobs()[0].state=="failed"
    with AcquisitionSession(**args) as session:
        session.pipeline.retry(job.job_id)
        session.pipeline.run_next("download",session._download)
        assert session.pipeline.jobs()[0].stage=="extract",session.pipeline.jobs()[0].error
        session.pipeline.run_next("extract",session._extract)
        assert session.pipeline.jobs()[0].stage=="artwork"
        assert session.digital.get_record(version)["origin"]=="application"
    assert len(origin.requests)==2 and origin.requests[-1].get_header("Range")=="bytes=32-"
