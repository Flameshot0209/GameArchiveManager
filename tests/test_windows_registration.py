import os
from pathlib import Path
import pytest
from game_archive_manager.core import windows_registration as w


@pytest.mark.skipif(os.name != "nt", reason="Windows shortcut qualification")
def test_shortcut_embeds_exact_launch_and_uninstall_arguments(tmp_path):
    target = Path(os.environ["WINDIR"]) / "System32/notepad.exe"
    # Isolated temporary shortcut only: no real Start menu or registry edits.
    link = tmp_path / "GAM test.lnk"
    w._shortcut(link, target, "--uninstall")
    assert w._shortcut_matches(link, target, "--uninstall")
    assert not w._shortcut_matches(link, target, "")
    with pytest.raises(ValueError, match="existing"):
        w._shortcut(link, target, "")

@pytest.mark.skipif(os.name != "nt", reason="Windows isolated registry qualification")
def test_real_per_user_registration_and_unregistration_in_isolated_keys(tmp_path, monkeypatch):
    import winreg
    from uuid import uuid4
    from test_standard_installation import installed
    from game_archive_manager.core.standard_installation import uninstall_standard_application
    root, digest, receipt = installed(tmp_path)
    programs=tmp_path/"programs"
    programs.mkdir()
    key=r"Software\\GAM-Qualification-"+uuid4().hex
    monkeypatch.setattr(w,"_KEY",key)
    try:
        w.register_standard(root,"1.0.0",confirmed=True,programs=programs)
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,key) as entry:
            assert winreg.QueryValueEx(entry,"InstallLocation")[0]==str(root)
            assert winreg.QueryValueEx(entry,"UninstallString")[0]==f'"{root / "GAM.exe"}" --uninstall'
            assert winreg.QueryValueEx(entry,"DisplayVersion")[0]=="1.0.0"
        assert w._shortcut_matches(programs/w._NAME/w._LINKS[0],root/"GAM.exe","")
        assert w._shortcut_matches(programs/w._NAME/w._LINKS[1],root/"GAM.exe","--uninstall")
        uninstall_standard_application(root,confirmed=True)
        w.unregister_standard(root,programs=programs)
        with pytest.raises(FileNotFoundError):
            winreg.OpenKey(winreg.HKEY_CURRENT_USER,key)
        assert not (programs/w._NAME).exists()
    finally:
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER,key)
        except FileNotFoundError:
            pass


@pytest.mark.skipif(os.name != "nt", reason="Windows isolated registry qualification")
def test_signed_standard_update_refreshes_only_owned_installed_apps_version(tmp_path, monkeypatch):
    import winreg
    from uuid import uuid4
    from test_package_maintenance import fixture
    from game_archive_manager.core import package_maintenance as m
    from game_archive_manager.core.portable_bootstrap import package_use_lock
    from game_archive_manager.core.standard_installation import uninstall_standard_application
    root, old, new, staged, trust = fixture(tmp_path, "standard")
    programs = tmp_path / "programs"
    programs.mkdir()
    key = r"Software\\GAM-Qualification-" + uuid4().hex
    monkeypatch.setattr(w, "_KEY", key)
    try:
        w.register_standard(root, "1.0.0", confirmed=True, programs=programs)
        assert m.apply_signed_update(root, old, staged, confirmed=True, **trust) == "1.1.0"
        with package_use_lock(root):
            m.mark_runtime_ready(root, new)
        assert m.finalize_package_update(root, confirmed_success=True) == new
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0,
                            winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as entry:
            assert winreg.QueryValueEx(entry, "DisplayVersion")[0] == "1.1.0"
            winreg.SetValueEx(entry, "InstallLocation", 0, winreg.REG_SZ, "foreign")
        assert not w.refresh_standard_version(root, "1.1.0", confirmed=True)
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0,
                            winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE) as entry:
            assert winreg.QueryValueEx(entry, "InstallLocation")[0] == "foreign"
            winreg.SetValueEx(entry, "InstallLocation", 0, winreg.REG_SZ, str(root))
        uninstall_standard_application(root, confirmed=True)
        w.unregister_standard(root, programs=programs)
        assert not (programs / w._NAME).exists()
    finally:
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
        except FileNotFoundError:
            pass

@pytest.mark.skipif(os.name != "nt", reason="Windows isolated registry qualification")
def test_foreign_second_shortcut_does_not_remove_first(tmp_path, monkeypatch):
    import winreg
    from uuid import uuid4
    from test_standard_installation import installed
    root, _, _ = installed(tmp_path)
    programs = tmp_path / "programs"
    programs.mkdir()
    key = r"Software\\GAM-Qualification-" + uuid4().hex
    monkeypatch.setattr(w, "_KEY", key)
    try:
        w.register_standard(root, "1.0.0", confirmed=True, programs=programs)
        folder = programs / w._NAME
        first, second = (folder / name for name in w._LINKS)
        second.unlink()
        w._shortcut(second, Path(os.environ["WINDIR"]) / "System32/notepad.exe", "")
        with pytest.raises(ValueError, match="Unknown shortcut"):
            w.unregister_standard(root, programs=programs)
        assert w._shortcut_matches(first, root / "GAM.exe", "")
        assert second.exists()
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key):
            pass
    finally:
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
        except FileNotFoundError:
            pass

@pytest.mark.skipif(os.name != "nt", reason="Windows isolated registration qualification")
@pytest.mark.parametrize("failure", ["shortcut", "registry", "existing"])
def test_failed_standard_registration_does_not_strand_installation(tmp_path, monkeypatch, failure):
    import winreg
    from uuid import uuid4
    from test_package_maintenance import package
    source = tmp_path / "source"
    digest = package(source, "standard", cmd=False)
    target = tmp_path / "installed"
    programs = tmp_path / "programs"
    programs.mkdir()
    key = r"Software\\GAM-Qualification-" + uuid4().hex
    monkeypatch.setattr(w, "_KEY", key)
    try:
        if failure == "shortcut":
            original = w._shortcut
            def interrupted(path, target, args):
                original(path, target, args)
                if args:
                    raise OSError("injected shortcut failure")
            monkeypatch.setattr(w, "_shortcut", interrupted)
        elif failure == "registry":
            original = winreg.SetValueEx
            def interrupted(handle, name, reserved, kind, value):
                if name == "DisplayVersion":
                    raise OSError("injected registry failure")
                original(handle, name, reserved, kind, value)
            monkeypatch.setattr(winreg, "SetValueEx", interrupted)
        else:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_WRITE) as existing:
                winreg.SetValueEx(existing, "foreign", 0, winreg.REG_SZ, "keep")
        with pytest.raises((OSError, ValueError)):
            w.install_registered_standard(source, target, digest, "1.0.0", confirmed=True, programs=programs)
        assert not target.exists()
        assert not (programs / w._NAME).exists()
        assert (source / "GAM.exe").exists()
        if failure == "existing":
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as existing:
                assert winreg.QueryValueEx(existing, "foreign")[0] == "keep"
        else:
            with pytest.raises(FileNotFoundError):
                winreg.OpenKey(winreg.HKEY_CURRENT_USER, key)
    finally:
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
        except FileNotFoundError:
            pass


@pytest.mark.skipif(os.name != "nt", reason="Windows isolated uninstall qualification")
@pytest.mark.parametrize("failure", ["foreign_shortcut", "modified_runtime", "active_runtime", "foreign_registry", "application_only", None])
def test_registered_uninstall_preflights_before_removing_data(tmp_path, monkeypatch, failure):
    import winreg
    from uuid import uuid4
    from test_standard_installation import installed
    from game_archive_manager.core import maintenance_worker as m
    from game_archive_manager.core.portable_bootstrap import package_use_lock
    from game_archive_manager.core.application_layout import ApplicationLayout
    from game_archive_manager.library.database import LibraryDatabase
    root, _, _ = installed(tmp_path)
    programs = tmp_path / "programs"
    programs.mkdir()
    parent = tmp_path / "profile"
    parent.mkdir()
    layout = ApplicationLayout.standard(parent, create=True)
    from game_archive_manager.application_startup import initialize_library
    initialize_library(layout)
    library = LibraryDatabase(layout.library_database())
    library.create_game("Synthetic Uninstall Data", "PS2")
    external = tmp_path / "external.iso"
    external.write_bytes(b"keep the game")
    key = r"Software\\GAM-Qualification-" + uuid4().hex
    monkeypatch.setattr(w, "_KEY", key)
    try:
        w.register_standard(root, "1.0.0", confirmed=True, programs=programs)
        folder = programs / w._NAME
        if failure == "foreign_shortcut":
            second = folder / w._LINKS[1]
            second.unlink()
            w._shortcut(second, Path(os.environ["WINDIR"]) / "System32/notepad.exe", "")
        elif failure == "modified_runtime":
            (root / "app/site/module.py").write_bytes(b"modified")
        elif failure == "foreign_registry":
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_WRITE) as entry:
                winreg.DeleteValue(entry, "InstallLocation")
        if failure == "active_runtime":
            with package_use_lock(root):
                with pytest.raises(RuntimeError, match="already running"):
                    m._uninstall_registered_standard(root, parent, remove_data=True, programs=programs)
        elif failure and failure != "application_only":
            with pytest.raises(ValueError):
                m._uninstall_registered_standard(root, parent, remove_data=True, programs=programs)
        else:
            (root/".gam-session-blupphdn"/"Microsoft"/"Windows"/"Caches").mkdir(parents=True)
            m._uninstall_registered_standard(root, parent, remove_data=failure is None, programs=programs)
        assert external.read_bytes() == b"keep the game"
        if failure and failure != "application_only":
            assert (root / "GAM.exe").exists()
            assert library.list_games()[0]["title"] == "Synthetic Uninstall Data"
            assert w._shortcut_matches(folder / w._LINKS[0], root / "GAM.exe", "")
        else:
            assert not root.exists()
            if failure == "application_only":
                assert library.list_games()[0]["title"] == "Synthetic Uninstall Data"
            else:
                assert not layout.root.exists()
            assert not folder.exists()
            with pytest.raises(FileNotFoundError):
                winreg.OpenKey(winreg.HKEY_CURRENT_USER, key)
    finally:
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
        except FileNotFoundError:
            pass

@pytest.mark.skipif(os.name != "nt", reason="Windows isolated registry qualification")
def test_atomic_registration_does_not_overwrite_racing_foreign_key(tmp_path, monkeypatch):
    import winreg
    from uuid import uuid4
    from test_standard_installation import installed
    root, _, _ = installed(tmp_path)
    programs = tmp_path / "programs"
    programs.mkdir()
    key = r"Software\\GAM-Qualification-" + uuid4().hex
    monkeypatch.setattr(w, "_KEY", key)
    original = w._shortcut
    def competing_registration(path, target, args):
        original(path, target, args)
        if args:
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, key, 0, winreg.KEY_WRITE) as entry:
                winreg.SetValueEx(entry, "foreign", 0, winreg.REG_SZ, "keep")
    monkeypatch.setattr(w, "_shortcut", competing_registration)
    try:
        with pytest.raises(ValueError, match="existing"):
            w.register_standard(root, "1.0.0", confirmed=True, programs=programs)
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as entry:
            assert winreg.QueryValueEx(entry, "foreign")[0] == "keep"
            assert winreg.QueryInfoKey(entry)[1] == 1
        assert not (programs / w._NAME).exists()
        assert (root / "GAM.exe").exists()
    finally:
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key)
        except FileNotFoundError:
            pass
