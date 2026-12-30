import hashlib
import sys
from pathlib import Path
from threading import Event
import pytest
from test_existing_archive import fixture
from game_archive_manager.library import conversion as c
from game_archive_manager.library.conversion_process import run_job
from game_archive_manager.library.tool_discovery import discover_tools
from game_archive_manager.library.managed_tools import review_tool, copy_tool
from test_connected_library import qapp

def digest(data):return hashlib.sha256(data).hexdigest()

def profile(hash_value,**changes):
    data=dict(format=1,name="Synthetic converter",platform="GBA",input_extension=".gba",
        output_extension=".cia",tool_sha256=hash_value,arguments=["-i","{input}","-o","{output}"],
        provenance="Synthetic test fixture only",max_output_bytes=4096,timeout_seconds=10)
    data.update(changes)
    return c.parse_profile(data)

@pytest.fixture
def prepared(fixture,tmp_path):
    session,lib,_,_,game=fixture
    raw=game.parent/"Homebrew.gba";raw.write_bytes(b"synthetic input")
    vid=lib.list_versions(lib.create_game("Synthetic Homebrew","GBA"))[0]["id"]
    session.digital.verify_file(vid,raw,expected_sha256=digest(raw.read_bytes()))
    source=tmp_path/"tools";source.mkdir()
    tool=source/"makerom.exe";tool.write_bytes(b"fake converter")
    inventory=discover_tools(source,session.layout.layout_id,confirmed=True)
    entry,=inventory["tools"]
    owned=Path(copy_tool(session.layout,review_tool(session.layout,inventory,entry,confirmed=True),confirmed=True))
    target=tmp_path/"derived";target.mkdir()
    return session,vid,raw,owned,target,profile(digest(tool.read_bytes()))

@pytest.mark.parametrize("change",[
    {"arguments":["{input}","{output}","C:/file"]},{"arguments":["{input}","{input}","{output}"]},
    {"arguments":["{input}","{output}","../file"]},{"output_extension":".exe"},
    {"input_extension":".zip"},{"timeout_seconds":0},{"tool_sha256":"x"}])
def test_unsafe_profile(change):
    with pytest.raises(ValueError):profile("a"*64,**change)

@pytest.mark.parametrize("independent",[False,True])
def test_convert(prepared,monkeypatch,independent):
    session,vid,raw,tool,target,p=prepared
    original=session.digital.get_record(vid)
    result=b"synthetic result"
    def fake(command,workspace,log,**kwargs):
        assert Path(command[0])==tool
        staged=Path(command[2]);assert staged!=raw and staged.read_bytes()==raw.read_bytes()
        assert Path(command[4])==kwargs["output"]
        kwargs["output"].write_bytes(result);Path(log).write_text("fixture")
    monkeypatch.setattr(c,"run_job",fake)
    plan=c.review(session,p,vid,target,"Homebrew.cia",expected_sha256=digest(result) if independent else None)
    with pytest.raises(PermissionError):c.convert(session,plan)
    path,sha,verified,evidence,cleanup=c.convert(session,plan,confirmed=True)
    assert Path(path).read_bytes()==result and sha==digest(result) and verified is independent
    assert not cleanup and (Path(evidence)/"complete.json").is_file()
    assert not (Path(evidence)/"input.gba").exists() and not (Path(evidence)/"result.cia").exists()
    assert raw.read_bytes()==b"synthetic input" and session.digital.get_record(vid)==original
    with pytest.raises((FileExistsError,ValueError)):c.review(session,p,vid,target,"Homebrew.cia")

@pytest.mark.parametrize("mode",["changed","tool","mismatch","cancel","overwrite"])
def test_refusal(prepared,monkeypatch,mode):
    session,vid,raw,tool,target,p=prepared
    original=session.digital.get_record(vid)
    def fake(command,workspace,log,**kwargs):
        assert mode=="mismatch"
        kwargs["output"].write_bytes(b"wrong");Path(log).write_text("fixture")
    monkeypatch.setattr(c,"run_job",fake)
    plan=c.review(session,p,vid,target,"Homebrew.cia",expected_sha256=digest(b"good"))
    if mode=="changed":raw.write_bytes(b"changed input!!")
    if mode=="tool":tool.write_bytes(b"bad converter!")
    if mode=="overwrite":(target/"Homebrew.cia").write_bytes(b"existing")
    with pytest.raises((ValueError,FileExistsError,OSError)):
        c.convert(session,plan,confirmed=True,cancelled=lambda:mode=="cancel")
    assert session.digital.get_record(vid)==original
    if mode=="overwrite":assert (target/"Homebrew.cia").read_bytes()==b"existing"
    else:assert not (target/"Homebrew.cia").exists()

@pytest.mark.skipif(sys.platform!="win32",reason="Native Windows Job Object required")
@pytest.mark.parametrize("mode",["success","timeout","child","cancel"])
def test_native_execution(tmp_path,mode):
    workspace=tmp_path;output=workspace/"output";log=workspace/"log"
    success="from pathlib import Path; import sys; Path(sys.argv[1]).write_bytes(b'hello')"
    code={"success":success,"timeout":"import time;time.sleep(30)",
          "child":"import subprocess,sys;subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)'])",
          "cancel":"import time;time.sleep(30)"}[mode]
    event=Event()
    if mode=="cancel":
        from threading import Timer
        timer=Timer(.5,event.set);timer.start()
    try:
        kwargs=dict(timeout=1 if mode=="timeout" else 10,max_output=10,output=output,cancelled=event.is_set)
        command=[sys.executable,"-I","-S","-B","-c",code,str(output)]
        if mode=="success":
            run_job(command,workspace,log,**kwargs);assert output.read_bytes()==b"hello"
        else:
            with pytest.raises(ValueError):run_job(command,workspace,log,**kwargs)
    finally:
        if mode=="cancel":timer.cancel()

def test_panel_controls(prepared,qapp):
    from game_archive_manager.library.conversion_panel import ConversionPanel
    session,vid,raw,tool,target,p=prepared
    panel=ConversionPanel(session)
    panel.profile=p;panel._populate()
    assert panel.games.currentData()==vid and panel.review_button.isEnabled()
    panel.folder.setText(str(target));panel.name.setText("new.cia");panel._review()
    assert panel.run_button.isEnabled()
    panel.name.setText("different.cia");assert not panel.run_button.isEnabled()
    assert panel.close()
