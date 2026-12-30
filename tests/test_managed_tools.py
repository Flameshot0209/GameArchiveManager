import hashlib
from pathlib import Path
import shutil
import pytest
from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.library.tool_discovery import discover_tools
from game_archive_manager.library.managed_tools import review_tool,copy_tool,list_managed
from game_archive_manager.core.standard_data_removal import remove_standard_data

pytestmark=pytest.mark.skipif(__import__('sys').platform!='win32',reason='Native Windows tool fixtures')

@pytest.fixture
def fixture(tmp_path):
    root=tmp_path/'portable';root.mkdir()
    layout=ApplicationLayout.portable(root,create=True)
    folder=tmp_path/'source';folder.mkdir()
    executable=folder/'makerom.exe';executable.write_bytes(b'not an executable')
    inventory=discover_tools(folder,layout.layout_id,confirmed=True)
    entry,=inventory['tools']
    return layout,executable,inventory,entry

def test_managed_copy_reopen_relocate_and_duplicate(fixture,tmp_path):
    layout,source,inventory,entry=fixture
    review=review_tool(layout,inventory,entry,confirmed=True)
    assert review.digest==hashlib.sha256(source.read_bytes()).hexdigest()
    result=Path(copy_tool(layout,review,confirmed=True))
    assert result.read_bytes()==source.read_bytes()
    assert copy_tool(layout,review,confirmed=True)==str(result)
    assert len(list_managed(layout))==1
    old=layout.root.parent;moved=tmp_path/'elsewhere'
    shutil.move(str(old),str(moved))
    relocated=ApplicationLayout.portable(moved)
    row,=list_managed(relocated)
    assert row[0]['sha256']==review.digest and row[1].read_bytes()==source.read_bytes()
    assert row[1].is_relative_to(relocated.root)

@pytest.mark.parametrize('mode',['unapproved_review','unapproved_copy','changed','foreign','cancelled'])
def test_managed_copy_refusals(fixture,mode):
    layout,source,inventory,entry=fixture
    if mode=='unapproved_review':
        with pytest.raises(PermissionError):review_tool(layout,inventory,entry)
    elif mode=='foreign':
        with pytest.raises(ValueError):review_tool(layout,inventory,{**entry,'path':str(source.parent/'another.exe')},confirmed=True)
    else:
        review=review_tool(layout,inventory,entry,confirmed=True)
        kwargs={'confirmed':True}
        if mode=='changed':source.write_bytes(b'changed')
        elif mode=='cancelled':kwargs['cancelled']=lambda:True
        else:kwargs['confirmed']=False
        with pytest.raises((ValueError,PermissionError)):copy_tool(layout,review,**kwargs)
    assert source.exists() and not list_managed(layout)

@pytest.mark.parametrize('changed',[False,True])
def test_uninstaller_never_removes_original_or_unknown_data(tmp_path,changed):
    from test_standard_data_removal import data
    parent,layout,archive=data(tmp_path)
    tools=tmp_path/'tools';tools.mkdir()
    source=tools/'makerom.exe';source.write_bytes(b'synthetic tool')
    inventory=discover_tools(tools,layout.layout_id,confirmed=True)
    review=review_tool(layout,inventory,inventory['tools'][0],confirmed=True)
    payload=Path(copy_tool(layout,review,confirmed=True))
    if changed:
        payload.write_bytes(b'X'*len(source.read_bytes()))
        with pytest.raises(ValueError):remove_standard_data(parent,confirmed=True,confirm_data_loss=True)
        assert layout.root.exists() and payload.exists()
    else:
        from test_standard_data_removal import detached_data_removal
        detached_data_removal(tmp_path,parent)
        assert not layout.root.exists()
    assert source.read_bytes()==b'synthetic tool'
    assert (archive/'game.iso').read_bytes()==b'irreplaceable'

def test_live_tool_copy_in_tab(fixture,monkeypatch):
    import time
    from PySide6.QtWidgets import QApplication,QMessageBox
    from game_archive_manager.library.tool_discovery_panel import ToolDiscoveryPanel
    app=QApplication.instance() or QApplication([])
    layout,source,inventory,entry=fixture
    panel=ToolDiscoveryPanel(layout)
    panel._record=inventory;panel._render();panel.table.selectRow(0);panel._controls()
    monkeypatch.setattr(QMessageBox,"question",lambda *a,**k:QMessageBox.StandardButton.Yes)
    assert panel.copy.isEnabled()
    panel.copy.click()
    for _ in range(600):
        app.processEvents()
        if not panel._job:break
        time.sleep(.02)
    assert panel._job is None,panel.status.text()
    assert len(list_managed(layout))==1,panel.status.text()
    assert 'Stored' in panel.managed.toPlainText()
    panel.close()
