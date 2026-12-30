import io
from dataclasses import replace
from email.message import Message
from threading import Event
from urllib.error import HTTPError
import pytest

from game_archive_manager.library.authorized_transport import AccessRule, AuthorizedHTTPS
from game_archive_manager.library.acquisition_session import AuthorizedRelease
from game_archive_manager.library.source_size_dialog import verify_sizes, format_size, SourceSizeDialog
from game_archive_manager.library.persistent_pipeline import PersistentPipeline
from test_resumable_download import _stages, Origin, URL
from test_persistent_pipeline import setup, _zip


class HeadResponse:
    def __init__(self, sizes, *, status=200, url=URL, encoding="identity"):
        self.headers = Message()
        for size in sizes:
            self.headers.add_header("Content-Length",size)
        self.headers["Content-Encoding"] = encoding
        self.status,self.url,self.closed = status,url,False

    def geturl(self):
        return self.url

    def read(self,*args):
        pytest.fail("HEAD must not read game bytes")

    def close(self):
        self.closed=True


class HeadOrigin:
    def __init__(self,response):
        self.response=response
        self.calls=[]

    def open(self,request,*,timeout):
        self.calls.append(request)
        assert request.get_method()=="HEAD"
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def transport(response):
    origin=HeadOrigin(response)
    return AuthorizedHTTPS([AccessRule("fixture.invalid","/allowed/","synthetic permission")],opener=origin),origin


@pytest.mark.parametrize("sizes,result",[(["1024"],1024),([],None),(["0"],False),(["8193"],False),
    (["1","1"],False),(["1, 2"],False),(["+100"],False),(["9"*17],False)])
def test_head_size(sizes,result):
    response=HeadResponse(sizes)
    client,origin=transport(response)
    if result is False:
        with pytest.raises(ValueError):
            client.probe_size(URL,max_bytes=8192)
    else:
        assert client.probe_size(URL,max_bytes=8192)==result
    assert response.closed and len(origin.calls)==1


@pytest.mark.parametrize("response",[HeadResponse(["100"],status=206),
    HeadResponse(["100"],url="https://other.invalid/"),HeadResponse(["100"],encoding="gzip")])
def test_head_rejects_unexpected_response(response):
    client,origin=transport(response)
    with pytest.raises(ValueError):
        client.probe_size(URL,max_bytes=8192)
    assert response.closed
    with pytest.raises(ValueError):
        client.probe_size("https://fixture.invalid/private/game.zip",max_bytes=8192)
    assert len(origin.calls)==1


def test_head_unsupported_no_get_fallback():
    error=HTTPError(URL,405,"Unsupported",Message(),io.BytesIO())
    client,origin=transport(error)
    assert client.probe_size(URL,max_bytes=8192) is None
    assert len(origin.calls)==1


def release(size=None,url=URL):
    return AuthorizedRelease("id","Synthetic","PS2","",url,"",expected_download_bytes=size)


@pytest.mark.parametrize("size",[0,-1,True,1.5,2**50+1])
def test_manifest_invalid_size(size):
    with pytest.raises(ValueError):
        release(size)


def test_batch_deduplicates_reports_mismatch_and_cancels():
    calls,rows=[],[]
    stop=Event()
    def probe(url,*,max_bytes):
        calls.append(url)
        return 1024
    def report(*row):
        rows.append(row)
        if len(rows)==2:
            stop.set()
    verify_sizes([release(1024),release(2048),release(url=URL+"2")],probe,4096,stop,report,delay=0)
    assert calls==[URL]
    assert rows==[(0,1024,"Matches catalog"),(1,1024,"Size mismatch")]
    assert "GB" in format_size(1024) and "GiB" in format_size(1024)


@pytest.mark.parametrize("delta",[0,1,-1])
def test_actual_download_enforces_catalog_size(tmp_path,setup,delta):
    payload=_zip()
    origin=Origin(payload,"ignored")
    # Successful full response rather than interrupted fixture first request.
    from test_resumable_download import Response
    origin.open=lambda request,timeout: Response(payload,total=len(payload))
    stages=_stages(setup,origin)
    with PersistentPipeline(tmp_path/"jobs.sqlite") as pipeline:
        job=pipeline.enqueue(setup[1],{"url":URL,"expected_download_bytes":len(payload)+delta})
        pipeline.run_next("download",stages.download)
        actual=pipeline.jobs()[0]
        assert actual.stage==("extract" if delta==0 else "download"),actual.error
        assert actual.state==("pending" if delta==0 else "failed")
        assert (setup[2]/job.job_id/"payload.zip").exists()==(delta==0)


def test_dialog_checks_only_on_explicit_request():
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest
    app=QApplication.instance() or QApplication([])
    calls=[]
    def probe(url,*,max_bytes):
        calls.append(url)
        return 100
    dialog=SourceSizeDialog([release(100)],probe,1024)
    assert not calls
    dialog.start()
    for i in range(100):
        if dialog.worker is None: break
        QTest.qWait(20)
    assert dialog.worker is None
    assert calls==[URL] and dialog.table.item(0,4).text()=="Matches catalog"
    dialog.close()
