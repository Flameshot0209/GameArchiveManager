"""Windows shell branding, including an actual HWND property-store round trip."""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from game_archive_manager.startup import ASSETS, _taskbar_properties
from game_archive_manager.core.windows_launcher import build_windows_launcher


def test_relaunch_properties_before_window_id(tmp_path):
    launcher = tmp_path / "GAM Portable" / "GAM.exe"
    properties = _taskbar_properties(launcher)
    assert [pid for pid, _ in properties] == [2, 3, 4, 5]
    assert dict(properties) == {
        2: f'"{launcher}"',
        3: f"{launcher},-32512",
        4: "Game Archive Manager",
        5: "GameArchiveManager.Desktop",
    }


# A real native Qt window is needed; the regular suite uses offscreen.
# Keep the native QApplication in a separate process to avoid mixing plugins.
NATIVE_PROBE = r"""
import ctypes
from ctypes import wintypes
from pathlib import Path
from uuid import UUID
import sys
from PySide6.QtWidgets import QApplication, QWidget
from game_archive_manager.startup import (
    configure_windows_identity, application_icon, apply_windows_taskbar_identity,
    _taskbar_properties,
)
class GUID(ctypes.Structure):
    _fields_ = [("bytes", ctypes.c_ubyte * 16)]
    @classmethod
    def parse(cls, value):
        return cls((ctypes.c_ubyte * 16).from_buffer_copy(UUID(value).bytes_le))
class KEY(ctypes.Structure):
    _fields_ = [("fmtid", GUID), ("pid", wintypes.DWORD)]
class VARIANT(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("reserved", ctypes.c_ushort * 3),
                ("data", ctypes.c_void_p * 2)]
configure_windows_identity()
app = QApplication([])
assert app.platformName() == "windows"
window = QWidget()
window.setWindowIcon(application_icon())
launcher = Path(sys.argv[1])
# Exercise the same Shell icon extraction API used by Windows.
icon_path, resource = dict(_taskbar_properties(launcher))[3].rsplit(",", 1)
extract = ctypes.windll.shell32.ExtractIconExW
extract.argtypes = [wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(wintypes.HICON),
                    ctypes.POINTER(wintypes.HICON), wintypes.UINT]
extract.restype = wintypes.UINT
large, small = wintypes.HICON(), wintypes.HICON()
assert extract(icon_path, int(resource), ctypes.byref(large), ctypes.byref(small), 1) >= 1
assert large.value and small.value
destroy = ctypes.windll.user32.DestroyIcon
destroy.argtypes = [wintypes.HICON]
for handle in (large, small):
    destroy(handle)
assert apply_windows_taskbar_identity(window, launcher), "shell property assignment failed"
get_store = ctypes.windll.shell32.SHGetPropertyStoreForWindow
get_store.argtypes = [wintypes.HWND, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
get_store.restype = ctypes.c_long
store = ctypes.c_void_p()
iid = GUID.parse("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99")
assert get_store(int(window.winId()), ctypes.byref(iid), ctypes.byref(store)) >= 0 and store
vtable = ctypes.cast(store, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
get_value = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(KEY),
                             ctypes.POINTER(VARIANT))(vtable[5])
release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])
clear = ctypes.windll.ole32.PropVariantClear
clear.argtypes = [ctypes.POINTER(VARIANT)]
clear.restype = ctypes.c_long
fmtid = GUID.parse("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3")
try:
    for pid, expected in _taskbar_properties(launcher):
        key, variant = KEY(fmtid, pid), VARIANT()
        assert get_value(store, ctypes.byref(key), ctypes.byref(variant)) >= 0
        try:
            assert variant.vt == 31
            assert ctypes.wstring_at(variant.data[0]) == expected, pid
        finally:
            clear(ctypes.byref(variant))
finally:
    release(store)
window.close()
print("NATIVE_TASKBAR_PROPERTIES_PASS")
"""


@pytest.mark.skipif(sys.platform != "win32", reason="requires real Windows shell")
def test_native_window_property_store(tmp_path):
    launcher = tmp_path / "GAM Portable" / "GAM.exe"
    launcher.parent.mkdir()
    build_windows_launcher(launcher, ASSETS / "app_icon.ico", "0" * 64)
    env = dict(os.environ, QT_QPA_PLATFORM="windows")
    result = subprocess.run([sys.executable, "-c", NATIVE_PROBE, str(launcher)],
                            env=env, capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "NATIVE_TASKBAR_PROPERTIES_PASS" in result.stdout
