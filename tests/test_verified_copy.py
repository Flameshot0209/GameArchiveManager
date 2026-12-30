import hashlib
import pytest
from game_archive_manager.library.verified_copy import exact_file, inspect_folder, copied_file

pytestmark=pytest.mark.skipif(__import__('sys').platform!='win32',reason='Requires native Windows handles')

@pytest.fixture
def files(tmp_path):
    source=tmp_path/'source.iso'; source.write_bytes(b'synthetic bytes'*1000)
    target=tmp_path/'target';target.mkdir()
    return source,target,exact_file(source),inspect_folder(target)[0],hashlib.sha256(source.read_bytes()).hexdigest()

def test_native_copy_and_explicit_retry(files):
    source,target,evidence,folder,digest=files
    with copied_file(evidence,folder,source.name,digest,confirmed=True) as (result,check):
        check()
        assert result.size_bytes==source.stat().st_size
    output=target/source.name
    assert output.read_bytes()==source.read_bytes()
    with copied_file(evidence,folder,source.name,digest,confirmed=True,reuse_matching=True) as (retry,check):
        check()
        assert retry.file_id==result.file_id
    assert list(target.iterdir())==[output]

@pytest.mark.parametrize('mode',['cancel','bad_digest','unapproved','collision','wrong_retry','changed_source','changed_folder','same_file'])
def test_refusal_never_loses_existing_bytes(files,mode):
    source,target,evidence,folder,digest=files
    destination=target/source.name
    opts={'confirmed':True}
    if mode=='cancel':opts['cancelled']=lambda:True
    elif mode=='bad_digest':digest='0'*64
    elif mode=='unapproved':opts['confirmed']=False
    elif mode in ('collision','wrong_retry'):
        destination.write_bytes(b'unrelated')
        if mode=='wrong_retry':opts['reuse_matching']=True
    elif mode=='changed_source':source.write_bytes(b'changed')
    elif mode=='changed_folder':
        target.rename(target.with_name('old'));target.mkdir()
    elif mode=='same_file':folder=inspect_folder(source.parent)[0]
    before=source.read_bytes()
    with pytest.raises((OSError,ValueError,PermissionError)):
        with copied_file(evidence,folder,source.name,digest,**opts):pass
    assert source.read_bytes()==before
    if mode in ('collision','wrong_retry'):assert destination.read_bytes()==b'unrelated'
    else:assert not destination.exists()
    assert not list(target.glob('.gam-copy-*'))


def test_destination_collision_during_native_publication(files,monkeypatch):
    from game_archive_manager.library.verified_copy import _CopyApi
    source,target,evidence,folder,digest=files
    original=_CopyApi.publish
    def racing(api,handle,name):
        (target/source.name).write_bytes(b'new unrelated file')
        return original(api,handle,name)
    monkeypatch.setattr(_CopyApi,'publish',racing)
    with pytest.raises(OSError):
        with copied_file(evidence,folder,source.name,digest,confirmed=True):pass
    assert (target/source.name).read_bytes()==b'new unrelated file'
    assert not list(target.glob('.gam-copy-*'))
