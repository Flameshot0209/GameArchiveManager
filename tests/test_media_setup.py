import hashlib
from pathlib import Path
import pytest
from test_existing_archive import fixture
from test_connected_library import qapp
from game_archive_manager.library import media_setup as m

pytestmark=pytest.mark.skipif(__import__("sys").platform!="win32",reason="Native Windows media fixtures")

def sha(data):return hashlib.sha256(data).hexdigest()

def profile(**changes):
    raw=dict(format=1,console="Synthetic console",model="Fixture model",provenance="Owner-authorized synthetic artifacts",
        filesystems=["NTFS","EXFAT","FAT32"],artifacts=[
        dict(source="readme.txt",target="readme.txt",size=3,sha256=sha(b"abc")),
        dict(source="nested/example.bin",target="data/example.bin",size=4,sha256=sha(b"1234"))])
    raw.update(changes);return m.parse_profile(raw)

@pytest.fixture
def setup(fixture,tmp_path):
    session,lib,vid,other,game=fixture
    source=tmp_path/"source";source.mkdir();(source/"nested").mkdir()
    (source/"readme.txt").write_bytes(b"abc");(source/"nested"/"example.bin").write_bytes(b"1234")
    target=tmp_path/"target";target.mkdir()
    return session,source,target,profile()

def test_prepare_and_matching_retry(setup):
    session,source,target,p=setup
    plan=m.review(session,p,source,target,authorized=True)
    assert plan.bytes_needed==7
    with pytest.raises(PermissionError):m.prepare(session,plan)
    before=session.digital.list_verified()
    paths=m.prepare(session,plan,confirmed=True)
    assert [Path(x).read_bytes() for x in paths]==[b"abc",b"1234"]
    assert (source/"nested"/"example.bin").read_bytes()==b"1234"
    assert session.digital.list_verified()==before
    retry=m.review(session,p,source,target,authorized=True)
    assert retry.bytes_needed==0 and all(x.existing for x in retry.entries)
    assert m.prepare(session,retry,confirmed=True)==paths

@pytest.mark.parametrize("mode",["unauthorized","conflict","bad_source","filesystem","missing","overlap","app","fat32"])
def test_refusal_before_writes(setup,mode,monkeypatch):
    session,source,target,p=setup
    kwargs={"authorized":True}
    if mode=="unauthorized":kwargs["authorized"]=False
    elif mode=="conflict":
        (target/"data").mkdir();(target/"data"/"example.bin").write_bytes(b"0000")
    elif mode=="bad_source":(source/"readme.txt").write_bytes(b"xyz")
    elif mode=="filesystem":monkeypatch.setattr(m,"_volume",lambda d:("test","UNKNOWN"))
    elif mode=="missing":(source/"readme.txt").unlink()
    elif mode=="overlap":target=source
    elif mode=="app":target=session.layout.root
    elif mode=="fat32":
        p=profile(artifacts=[dict(source="readme.txt",target="readme.txt",size=2**32,sha256=sha(b"abc"))])
        monkeypatch.setattr(m,"_volume",lambda d:("test","FAT32"))
    with pytest.raises((ValueError,PermissionError,OSError)):m.review(session,p,source,target,**kwargs)
    if mode not in ("overlap","app"):assert not (target/"readme.txt").exists()

@pytest.mark.parametrize("mode",["changed","new_destination","cancelled","directory_swap"])
def test_changed_review(setup,mode):
    session,source,target,p=setup
    (target/"data").mkdir()
    plan=m.review(session,p,source,target,authorized=True)
    if mode=="changed":(source/"readme.txt").write_bytes(b"xyz")
    elif mode=="new_destination":(target/"readme.txt").write_bytes(b"new")
    elif mode=="directory_swap":
        (target/"data").rename(target/"old-data");(target/"data").mkdir()
    with pytest.raises((ValueError,OSError)):
        m.prepare(session,plan,confirmed=True,cancelled=lambda:mode=="cancelled")
    if mode=="new_destination":assert (target/"readme.txt").read_bytes()==b"new"
    else:assert not (target/"readme.txt").exists()

def test_partial_retry(setup,monkeypatch):
    session,source,target,p=setup
    plan=m.review(session,p,source,target,authorized=True)
    original=m.copied_file
    def fail(source,folder,name,*a,**kw):
        if name=="example.bin":raise OSError("Synthetic interruption")
        return original(source,folder,name,*a,**kw)
    monkeypatch.setattr(m,"copied_file",fail)
    with pytest.raises(OSError):m.prepare(session,plan,confirmed=True)
    assert (target/"readme.txt").read_bytes()==b"abc"
    assert not (target/"data"/"example.bin").exists()
    monkeypatch.setattr(m,"copied_file",original)
    again=m.review(session,p,source,target,authorized=True)
    assert again.bytes_needed==4
    assert len(m.prepare(session,again,confirmed=True))==2

@pytest.mark.parametrize("name",["../x","C:/x","/x","a\\b","a//b","CON","a/.gam-copy-b","a/x.part","x."])
def test_unsafe_profile(name):
    with pytest.raises(ValueError):profile(artifacts=[dict(source="readme.txt",target=name,size=3,sha256=sha(b"abc"))])

@pytest.mark.parametrize("name",["a","a/b","A/b","A"])
def test_colliding_profile(name):
    a=dict(source="readme.txt",target="a/b",size=3,sha256=sha(b"abc"))
    with pytest.raises(ValueError):profile(artifacts=[a,dict(a,target=name)])

def test_controls(setup,qapp):
    from game_archive_manager.library.media_setup_panel import MediaSetupPanel
    session,source,target,p=setup
    panel=MediaSetupPanel(session)
    panel.profile=p;panel.source.setText(str(source));panel.target.setText(str(target))
    assert not panel.review_button.isEnabled()
    panel.authorized.setChecked(True);assert panel.review_button.isEnabled()
    panel._plan=m.review(session,p,source,target,authorized=True);panel._state()
    assert panel.run_button.isEnabled()
    panel.authorized.setChecked(False);assert not panel.run_button.isEnabled()
    assert panel.close()


def test_exact_root_read_only_opt_in(setup):
    from game_archive_manager.library.verified_copy import inspect_folder
    session,source,target,p=setup
    root=target.anchor
    with pytest.raises(ValueError):inspect_folder(root)
    evidence,free=inspect_folder(root,allow_root=True)
    assert Path(evidence.path)==Path(root) and free>=0
    # Root containing application data is still not writable by the wizard.
    with pytest.raises(ValueError):m.review(session,p,source,root,authorized=True)
