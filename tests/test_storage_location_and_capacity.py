import os
from types import SimpleNamespace
import pytest
from game_archive_manager.library.storage_location import capture_windows_folder, resolve_windows_folder
from game_archive_manager.library.runtime_capacity import RuntimeCapacityGate
from game_archive_manager.library.storage_reservation import CapacityReading

ID="12345678-1234-1234-1234-123456789abc"
OTHER="87654321-1234-1234-1234-123456789abc"


@pytest.mark.skipif(os.name!="nt",reason="Windows volume paths")
def test_volume_folder_resolution_rejects_missing_reused_and_ambiguous_mounts(tmp_path):
    folder=tmp_path/"storage"
    folder.mkdir()
    root=folder.anchor
    class Api:
        mounts=(root,)
        identity=ID
        def mount_paths(self,name):
            assert name=="\\\\?\\Volume{"+ID+"}\\"
            return self.mounts
        def root_volume_name(self,drive):
            assert drive==root
            return self.identity
    api=Api()
    value=capture_windows_folder(folder,api=api)
    assert value["volume"]["id"]==ID
    assert resolve_windows_folder(value["volume"],api=api)==folder
    api.identity=OTHER
    with pytest.raises(ValueError,match="another volume"):
        resolve_windows_folder(value["volume"],api=api)
    api.identity=ID
    api.mounts=()
    with pytest.raises(ValueError,match="no unique"):
        resolve_windows_folder(value["volume"],api=api)
    api.mounts=(root,"Q:\\")
    with pytest.raises(ValueError,match="no unique"):
        resolve_windows_folder(value["volume"],api=api)
    with pytest.raises(ValueError):
        resolve_windows_folder({"id":ID,"path":"..\\foreign"},api=api)


@pytest.mark.skipif(os.name!="nt",reason="Windows native path")
def test_native_volume_folder_and_app_profile(tmp_path):
    from game_archive_manager.core.application_layout import ApplicationLayout
    from game_archive_manager.library.application_profiles import configured_destination, parse_application_profile, default_artwork_settings
    parent=tmp_path/"app"
    parent.mkdir()
    layout=ApplicationLayout.standard(parent,create=True)
    folder=tmp_path/"game-folder"
    folder.mkdir()
    selection=configured_destination(layout,folder)
    assert "volume" in selection
    assert resolve_windows_folder(selection["volume"])==folder
    data=dict(format=1,destination=selection,release_rules=[],releases=[],
              artwork=default_artwork_settings(),limits={"download_bytes":4096,"extracted_bytes":4096})
    assert parse_application_profile(layout,data)["destination"]==folder


def test_capacity_view_shared_reservation_and_offline():
    free={"stage":1000,"out":1000}
    def sample(path):
        if path not in free:
            raise OSError("offline")
        return "same",CapacityReading(free[path],free[path])
    gate=RuntimeCapacityGate(floor=100,sample=lambda p:sample(str(p)))
    with gate.reserve("stage","download",300,overhead=10):
        rows=gate.report("stage","out")
        assert [r["available"] for r in rows]==[590,590]
        assert [r["reserved"] for r in rows]==[310,310]
        del free["out"]
        rows=gate.report("stage","out")
        assert rows[0]["available"]==590 and "unavailable" in rows[1]["error"]


def test_capacity_dialog_async_shared_volume(qtbot=None):
    from PySide6.QtWidgets import QApplication
    from PySide6.QtTest import QTest
    from game_archive_manager.library.storage_capacity_dialog import StorageCapacityDialog
    app=QApplication.instance() or QApplication([])
    gate=RuntimeCapacityGate(floor=10,sample=lambda p:("same",CapacityReading(100,100)))
    dialog=StorageCapacityDialog(SimpleNamespace(capacity=gate,staging="stage",destination="out"))
    for _ in range(100):
        if dialog.refresh_button.isEnabled():break
        QTest.qWait(10)
    assert dialog.refresh_button.isEnabled()
    assert "Shared storage volume" in dialog.info.text()
    assert "90 bytes" in dialog.info.text()
    dialog.close()
