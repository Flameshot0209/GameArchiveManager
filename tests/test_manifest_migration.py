from pathlib import Path
from hashlib import sha256
import io,zipfile,time
import pytest
from test_existing_archive import fixture
from test_application_acquisition_session import FixtureTransport,FixtureCovers,_png,_wait
from game_archive_manager.library.archive_manifest import _manifest
from game_archive_manager.library.archive_migration import preview,migrate,canonical_migration_registered
from game_archive_manager.library.existing_archive import remembered,recheck_remembered
from game_archive_manager.library.acquisition_session import AcquisitionSession,AuthorizedRelease
from game_archive_manager.library.authorized_transport import AccessRule
from game_archive_manager.library.artwork_providers import ArtworkResolver

pytestmark=pytest.mark.skipif(__import__('sys').platform!='win32',reason='Native Windows migration')

def make_archive(fixture):
    session,lib,vid,other,game=fixture
    root=game.parent/'Directory Output';root.mkdir()
    (root/'nested').mkdir();(root/'empty').mkdir()
    contents={'data.bin':b'payload','nested/empty.bin':b'','nested/second.iso':b'other bytes'}
    for name,data in contents.items(): (root/name).write_bytes(data)
    evidence=_manifest(['empty','nested'],[dict(path=name,size=len(data),sha256=sha256(data).hexdigest()) for name,data in sorted(contents.items())])
    session.digital.register_manifest(vid,root,evidence)
    return session,vid,root,contents,evidence

def test_manifest_migrate_recheck_and_retry(fixture,tmp_path):
    session,vid,root,contents,evidence=make_archive(fixture)
    dest=tmp_path/'replacement';dest.mkdir()
    src,target,_,items=preview(session,root.parent,dest)
    item,=items
    assert not item.reason,item.reason
    before=session.digital.get_record(vid)
    path=Path(migrate(session,src,target,item,confirmed=True))
    assert {**before,'file_path':str(path)}==session.digital.get_record(vid)
    for name,data in contents.items():assert (path/name).read_bytes()==(root/name).read_bytes()==data
    assert (path/'empty').is_dir()
    record,=remembered(session.digital)
    assert recheck_remembered(session,record,confirmed=True)==(str(path),1)
    (path/'nested/second.iso').write_bytes(b'wrong bytes')
    with pytest.raises(ValueError):recheck_remembered(session,record,confirmed=True)

@pytest.mark.parametrize('mode',['foreign_file','bad_member','cancel','stale_source','matching_subset','missing_empty'])
def test_manifest_copy_refusals_and_explicit_resume(fixture,tmp_path,mode):
    session,vid,root,contents,evidence=make_archive(fixture)
    dest=tmp_path/'replacement';dest.mkdir()
    targetpath=dest/root.name
    if mode in ('foreign_file','bad_member','matching_subset'):
        targetpath.mkdir()
        if mode=='foreign_file':(targetpath/'foreign.bin').write_bytes(b'keep')
        else:(targetpath/'data.bin').write_bytes(b'bad' if mode=='bad_member' else contents['data.bin'])
    src,target,_,items=preview(session,root.parent,dest)
    item,=items
    before=session.digital.get_record(vid)
    if mode=='stale_source':(root/'data.bin').write_bytes(b'changed')
    if mode=='missing_empty':(root/'empty').rmdir()
    if mode=='matching_subset':
        with pytest.raises(FileExistsError):migrate(session,src,target,item,confirmed=True)
        assert migrate(session,src,target,item,confirmed=True,retry=True)==str(targetpath)
        assert (targetpath/'nested/empty.bin').stat().st_size==0
    else:
        with pytest.raises((ValueError,OSError)):migrate(session,src,target,item,confirmed=True,retry=True,cancelled=lambda:mode=='cancel')
        assert session.digital.get_record(vid)==before and root.exists()
        if mode=='foreign_file':assert (targetpath/'foreign.bin').read_bytes()==b'keep'
        if mode=='bad_member':assert (targetpath/'data.bin').read_bytes()==b'bad'

def test_completed_directory_job_migrates_without_rebinding(tmp_path):
    from game_archive_manager.core.application_layout import ApplicationLayout
    from game_archive_manager.library.database import LibraryDatabase
    from game_archive_manager.library.digital import DigitalArchive
    base=tmp_path/'portable';base.mkdir()
    layout=ApplicationLayout.portable(base,create=True)
    lib=LibraryDatabase(layout.library_database());lib.initialize()
    digital=DigitalArchive(layout.library_database());digital.initialize()
    vid=lib.list_versions(lib.create_game('Synthetic Multi','PS2'))[0]['id']
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,'w') as z:
        z.writestr('file.iso',b'synthetic')
        z.writestr('nested/data.bin',b'other')
        z.writestr('nested/empty.bin',b'')
    payload=buf.getvalue()
    dest=tmp_path/'archive';dest.mkdir()
    replacement=tmp_path/'replacement';replacement.mkdir()
    release=AuthorizedRelease(vid,'Synthetic Multi','PS2','','https://fixture.invalid/allowed/multi.zip',sha256(payload).hexdigest())
    params=dict(layout=layout,destination=dest,releases=[release],
        access_rules=[AccessRule('fixture.invalid','/allowed/','synthetic permission')],
        artwork_resolver=ArtworkResolver([FixtureCovers()],lambda *a,**k:_png()),may_use_artwork=lambda c:True,
        max_download_bytes=4096,max_extracted_bytes=4096,transport=FixtureTransport(payload))
    with AcquisitionSession(**params) as session:
        session.queue_console('PS2');session.start()
        job,=_wait(session.pipeline);assert job.state=='complete',job.error
        session.stop_after_current()
        deadline=time.monotonic()+5
        while session.pipeline.worker_state()!='stopped' and time.monotonic()<deadline:time.sleep(.02)
        src,target,_,items=preview(session,dest,replacement)
        item,=items
        assert not item.reason,item.reason
        result=migrate(session,src,target,item,confirmed=True)
        assert canonical_migration_registered(digital,job)
    with AcquisitionSession(**params) as session:
        assert not session.relocation_issues,session.relocation_issues
        assert digital.get_record(vid)['file_path']==result
