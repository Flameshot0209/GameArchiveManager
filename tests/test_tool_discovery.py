import os
import time
from pathlib import Path
import pytest

from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.core.tool_discovery_record import read_record, save_record, validate_record
from game_archive_manager.library.tool_discovery import classify_tool, discover_tools

VOLUME = "01234567-89ab-4cde-8012-3456789abcde"


@pytest.mark.parametrize("name,category", [
    (r"C:\Tools\BIOS\scph1001.bin", "BIOS / firmware"),
    (r"C:\Tools\ARK-4\ARK_Loader.pbp", "ARK-4"),
    (r"C:\Tools\AOS.zip", "AOS"),
    (r"C:\Tools\makerom.exe", "Conversion utility"),
    (r"C:\Tools\GodMode9.firm", "Homebrew / console setup"),
    (r"C:\Tools\archive-helper.ps1", "Automation script"),
    (r"C:\Tools\game.bin", None),
    (r"C:\Tools\unknown.exe", None),
])
def test_classification_only_identifies_candidates(name, category):
    assert classify_tool(name) == category


def record(layout):
    return {"format":1, "layout_id":layout.layout_id, "directory":r"C:\Tools",
            "volume_id":VOLUME, "complete":True, "entries_seen":1, "issues":[],
            "tools":[{"path":r"C:\Tools\makerom.exe","category":"Conversion utility","size_bytes":7}]}


def test_record_confirmation_stale_state_and_foreign_path(tmp_path):
    layout = ApplicationLayout.portable(tmp_path, create=True)
    data = record(layout)
    with pytest.raises(PermissionError):
        save_record(layout, data, None)
    first = save_record(layout, data, None, confirmed=True)
    assert read_record(layout) == (data, first)
    with pytest.raises(ValueError, match="changed"):
        save_record(layout, data, None, confirmed=True)
    foreign = record(layout)
    foreign["tools"][0]["path"] = r"C:\Other\makerom.exe"
    with pytest.raises(ValueError, match="outside"):
        save_record(layout, foreign, first, confirmed=True)
    assert read_record(layout) == (data, first)


@pytest.mark.skipif(os.name != "nt", reason="Native Windows metadata inventory")
def test_native_selected_folder_only_and_cancellation(tmp_path):
    layout = ApplicationLayout.standard(tmp_path, create=True)
    selected = tmp_path / "Selected Tools"
    selected.mkdir()
    (selected / "ARK-4").mkdir()
    fixtures = {selected/"makerom.exe":b"not executable",
                selected/"ARK-4"/"EBOOT.PBP":b"synthetic",
                selected/"unknown.exe":b"unknown",
                selected/"ordinary.iso":b"not a tool",
                tmp_path/"outside.ps1":b"not in scope"}
    for path, value in fixtures.items():
        path.write_bytes(value)
    with pytest.raises(PermissionError):
        discover_tools(selected, layout.layout_id)
    found = discover_tools(selected, layout.layout_id, confirmed=True)
    assert found["complete"] and {Path(item["path"]).name for item in found["tools"]} == {"makerom.exe", "EBOOT.PBP"}
    assert found["entries_seen"] == 5
    assert all(path.read_bytes() == content for path, content in fixtures.items())
    stopped = discover_tools(selected, layout.layout_id, confirmed=True, cancelled=lambda: True)
    assert not stopped["complete"] and stopped["tools"] == [] and "cancelled" in stopped["issues"][0]["reason"]
    with pytest.raises(ValueError):
        discover_tools(selected.anchor, layout.layout_id, confirmed=True)


@pytest.mark.skipif(os.name != "nt", reason="Native Windows metadata inventory")
def test_menu_workspace_scan_save_and_reopen(tmp_path):
    from PySide6.QtWidgets import QApplication
    qapp = QApplication.instance() or QApplication([])
    from game_archive_manager.application_startup import open_session
    from game_archive_manager.app import MainWindow
    layout = ApplicationLayout.portable(tmp_path, create=True)
    folder = tmp_path / "Approved"
    folder.mkdir()
    (folder/"makerom.exe").write_bytes(b"synthetic cannot execute")
    session = open_session(layout)
    window = MainWindow(application_acquisition_session=session)
    window.show()
    try:
        panel = window.application_library_view.connected_panel
        panel.library_menu.populate()
        assert "Discover Existing Tools..." in [a.text() for a in panel.library_menu.menu().actions()]
        assert panel.open_tool_discovery()
        discovery = panel.tool_discovery_panel
        discovery.directory.setText(str(folder))
        discovery._controls()
        discovery.scan.click()
        panel.workspace_tabs.setCurrentWidget(panel.workspace_tabs.primary)
        deadline=time.monotonic()+20
        while discovery._job is not None and time.monotonic()<deadline:
            qapp.processEvents()
            time.sleep(.02)
        assert discovery._job is None
        assert discovery.table.rowCount()==1 and discovery.save.isEnabled()
        assert read_record(layout)==(None,None)
        discovery.save.click()
        assert read_record(layout)[0]["tools"][0]["category"]=="Conversion utility"
        assert panel._close_tool_discovery()
        assert panel.open_tool_discovery()
        assert panel.tool_discovery_panel.table.rowCount()==1
        assert not panel.tool_discovery_panel.save.isEnabled()
    finally:
        window.close()
        qapp.processEvents()


def test_complete_data_removal_only_removes_reviewed_inventory(tmp_path):
    from test_standard_data_removal import data
    from game_archive_manager.core.standard_data_removal import remove_standard_data
    parent, layout, archive = data(tmp_path)
    save_record(layout, record(layout), None, confirmed=True)
    remove_standard_data(parent, confirmed=True, confirm_data_loss=True)
    assert not layout.root.exists()
    assert (archive/"game.iso").read_bytes()==b"irreplaceable"
