from pathlib import Path
from hashlib import sha256
import pytest
from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.library.acquisition_session import AcquisitionSession,AuthorizedRelease
from game_archive_manager.library.artwork_providers import ArtworkResolver
from game_archive_manager.library.authorized_transport import AccessRule
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.legacy_cleanup import review_partial,cleanup,receipts
from test_application_acquisition_session import FixtureTransport,_zip

pytestmark=pytest.mark.skipif(__import__('sys').platform!='win32',reason='Native Windows cleanup fixtures')

@pytest.fixture
def fixture(tmp_path):
    parent=tmp_path/'portable';parent.mkdir()
    layout=ApplicationLayout.portable(parent,create=True)
    lib=LibraryDatabase(layout.library_database());lib.initialize()
    digital=DigitalArchive(layout.library_database());digital.initialize()
    version=lib.list_versions(lib.create_game('Synthetic Adventure','PS2'))[0]['id']
    other=lib.list_versions(lib.create_game('Unrelated','PS2'))[0]['id']
    dest=tmp_path/'archive';dest.mkdir()
    legacy=tmp_path/'legacy';legacy.mkdir()
    partial=legacy/'fixture.zip.part';partial.write_bytes(b'synthetic partial')
    data=_zip()
    release=AuthorizedRelease(version,'Synthetic Adventure','PS2','','https://fixture.invalid/approved/fixture.zip',
        sha256(data).hexdigest(),expected_download_bytes=len(data))
    other_release=AuthorizedRelease(other,'Unrelated','PS2','','https://fixture.invalid/approved/other.zip',sha256(data).hexdigest(),expected_download_bytes=len(data))
    params=dict(layout=layout,destination=dest,releases=[release,other_release],
        access_rules=[AccessRule('fixture.invalid','/approved/','synthetic authorization')],
        artwork_resolver=ArtworkResolver([],lambda *a,**k:None),may_use_artwork=lambda c:False,
        max_download_bytes=4096,max_extracted_bytes=4096,transport=FixtureTransport(data))
    with AcquisitionSession(**params) as session:
        yield session,partial,release,other,params

def review(session,partial,release,**kwargs):
    args=dict(previous_url=release.url,previous_size=partial.stat().st_size,
              previous_sha256=sha256(partial.read_bytes()).hexdigest(),
              provenance='Synthetic prior downloader receipt, owner confirms abandoned',confirmed=True)
    args.update(kwargs)
    return review_partial(session,release.platform,release.version_id,partial,**args)

def test_native_cleanup_queues_exact_replacement_first(fixture,monkeypatch):
    session,partial,release,other,params=fixture
    from game_archive_manager.library.verified_copy import _CopyApi
    original=_CopyApi.discard
    def checked(api,handle):
        job,=session.pipeline.jobs()
        assert job.version_id==release.version_id
        record,=receipts(session.layout)
        assert record[1]==job.job_id and 'not confirmed' in record[2]
        return original(api,handle)
    monkeypatch.setattr(_CopyApi,'discard',checked)
    unrelated=partial.parent/'unrelated.zip.part';unrelated.write_bytes(b'unrelated')
    reviewed=review(session,partial,release)
    assert not session.pipeline.jobs()
    job_id=cleanup(session,reviewed,confirmed=True)
    assert not partial.exists() and unrelated.read_bytes()==b'unrelated'
    assert session.pipeline.jobs()[0].job_id==job_id
    assert len(session.pipeline.jobs())==1 and not params['transport'].calls
    assert receipts(session.layout)[0][2]=='Exact partial deleted; replacement queued'

@pytest.mark.parametrize('mode',['wrong_url','wrong_digest','wrong_size','not_confirmed','complete_file','registered','stale','busy','cancel'])
def test_cleanup_refuses_unsafe_evidence(fixture,mode):
    session,partial,release,other,params=fixture
    before=partial.read_bytes()
    kwargs={}
    if mode=='wrong_url':kwargs['previous_url']='https://fixture.invalid/approved/other.zip'
    elif mode=='wrong_digest':kwargs['previous_sha256']='0'*64
    elif mode=='wrong_size':kwargs['previous_size']=len(before)+1
    elif mode=='complete_file':kwargs['previous_size']=release.expected_download_bytes
    elif mode=='not_confirmed':kwargs['confirmed']=False
    elif mode=='registered':session.digital.verify_file(other,partial)
    if mode in ['wrong_url','wrong_digest','wrong_size','not_confirmed','complete_file','registered']:
        with pytest.raises((ValueError,PermissionError)):review(session,partial,release,**kwargs)
    else:
        reviewed=review(session,partial,release)
        if mode=='stale':partial.write_bytes(b'changed');before=b'changed'
        if mode=='busy':
            with session.archive_review_operation():
                with pytest.raises(RuntimeError):cleanup(session,reviewed,confirmed=True)
        else:
            with pytest.raises(ValueError):cleanup(session,reviewed,confirmed=True,cancelled=lambda:mode=='cancel')
    assert partial.read_bytes()==before and not session.pipeline.jobs()
    assert not receipts(session.layout)

def test_deletion_failure_recovers_without_duplicate_queue(fixture,monkeypatch):
    session,partial,release,other,params=fixture
    from game_archive_manager.library.verified_copy import _CopyApi
    original=_CopyApi.discard
    reviewed=review(session,partial,release)
    def refuse(*args):raise OSError('synthetic deletion refusal')
    monkeypatch.setattr(_CopyApi,'discard',refuse)
    with pytest.raises(OSError):cleanup(session,reviewed,confirmed=True)
    assert partial.exists()
    job,=session.pipeline.jobs()
    assert receipts(session.layout)[0][2]=='Replacement queued; deletion not confirmed'
    monkeypatch.setattr(_CopyApi,'discard',original)
    assert cleanup(session,reviewed,confirmed=True)==job.job_id
    assert len(session.pipeline.jobs())==1 and not partial.exists()


def test_live_cleanup_tab_and_reopen(fixture,monkeypatch):
    import time
    from PySide6.QtWidgets import QApplication,QMessageBox
    from game_archive_manager.app import MainWindow
    app=QApplication.instance() or QApplication([])
    session,partial,release,other,params=fixture
    window=MainWindow(application_acquisition_session=session)
    panel=window.application_library_view.connected_panel
    def wait(tool):
        for _ in range(500):
            app.processEvents()
            if tool._job is None:return
            time.sleep(.02)
        pytest.fail(tool.status.text())
    try:
        panel.library_menu.populate()
        assert 'Review Legacy Partial Downloads...' in [a.text() for a in panel.library_menu.menu().actions()]
        assert panel.open_legacy_cleanup()
        tool=panel.legacy_cleanup_panel
        tool.search.setText(release.title);assert tool.version.count()==1
        tool.path.setText(str(partial));tool.previous_url.setText(release.url)
        tool.previous_size.setText(str(partial.stat().st_size))
        tool.previous_hash.setText(sha256(partial.read_bytes()).hexdigest())
        tool.provenance.setText('Synthetic original downloader receipt confirms abandoned')
        monkeypatch.setattr(QMessageBox,'question',lambda *a,**k:QMessageBox.StandardButton.Yes)
        assert tool.review.isEnabled()
        tool.review.click();wait(tool)
        assert tool.delete.isEnabled(),tool.status.text()
        tool.delete.click();wait(tool)
        assert not partial.exists(),tool.status.text()
        assert 'Exact partial deleted' in tool.history.toPlainText()
        assert panel._close_legacy_cleanup()
        assert panel.open_legacy_cleanup()
        assert 'Exact partial deleted' in panel.legacy_cleanup_panel.history.toPlainText()
    finally:
        window.close();app.processEvents()

def test_cleanup_receipts_are_application_data_only(tmp_path):
    from test_standard_data_removal import data
    from game_archive_manager.core.standard_data_removal import remove_standard_data
    parent,layout,archive=data(tmp_path)
    lib=LibraryDatabase(layout.library_database())
    version=lib.list_versions(lib.create_game('Synthetic Legacy','PS2'))[0]['id']
    legacy=tmp_path/'legacy';legacy.mkdir()
    partial=legacy/'only.zip.part';partial.write_bytes(b'partial')
    remaining=legacy/'keep.zip.part';remaining.write_bytes(b'keep')
    payload=_zip()
    release=AuthorizedRelease(version,'Synthetic Legacy','PS2','','https://fixture.invalid/allowed/file.zip',
        sha256(payload).hexdigest(),expected_download_bytes=len(payload))
    with AcquisitionSession(layout=layout,destination=archive,releases=[release],
         access_rules=[AccessRule('fixture.invalid','/allowed/','synthetic permission')],
         artwork_resolver=ArtworkResolver([],lambda *a,**k:None),may_use_artwork=lambda c:False,
         transport=FixtureTransport(payload),max_download_bytes=4096,max_extracted_bytes=4096) as session:
        cleanup(session,review(session,partial,release),confirmed=True)
    from test_standard_data_removal import detached_data_removal
    detached_data_removal(tmp_path,parent)
    assert not layout.root.exists()
    assert remaining.read_bytes()==b'keep'
    assert (archive/'game.iso').read_bytes()==b'irreplaceable'
