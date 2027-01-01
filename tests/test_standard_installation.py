import pytest
from game_archive_manager.core import standard_installation as s
from game_archive_manager.core.portable_bootstrap import package_use_lock, verify_payload
from test_package_maintenance import package


def installed(tmp_path):
    source = tmp_path / "source"
    digest = package(source, "standard", cmd=False)
    root = tmp_path / "installed"
    receipt = s.install_standard_package(source, root, digest, confirmed=True)
    return root, digest, receipt


def test_standard_only_removes_installed_files_and_never_games_or_data(tmp_path):
    root, digest, receipt = installed(tmp_path)
    verify_payload(root, digest)
    data = root / "GAM-data"
    data.mkdir()
    (data / "archive.zip").write_bytes(b"game")
    (root / "my-game.iso").write_bytes(b"game")
    with package_use_lock(root):
        with pytest.raises(RuntimeError, match="already running"):
            s.uninstall_standard_application(root, confirmed=True)
    with pytest.raises(PermissionError):
        s.uninstall_standard_application(root)
    assert s.uninstall_standard_application(root, confirmed=True) == ("GAM-data", "my-game.iso")
    assert s.uninstall_standard_application(root, confirmed=True) == ("GAM-data", "my-game.iso")
    assert not (root / "app").exists()
    assert not (root / "GAM.exe").exists()
    assert receipt.exists()
    assert (data / "archive.zip").read_bytes() == b"game"
    assert (root / "my-game.iso").read_bytes() == b"game"


@pytest.mark.parametrize("name", ["app/site/user-game.zip", "app/site/module.py"])
def test_uninstaller_refuses_unfamiliar_or_modified_runtime(tmp_path, name):
    root, digest, receipt = installed(tmp_path)
    (root / name).write_bytes(b"unknown")
    with pytest.raises(ValueError, match="Unknown or modified"):
        s.uninstall_standard_application(root, confirmed=True)
    assert (root / name).read_bytes() == b"unknown"
    assert (root / "GAM.exe").exists()


def test_uninstaller_rejects_relocated_standard_and_portable_source(tmp_path):
    root, digest, receipt = installed(tmp_path)
    import shutil
    moved = tmp_path / "copy"
    shutil.copytree(root, moved)
    with pytest.raises(ValueError, match="ownership receipt"):
        s.uninstall_standard_application(moved, confirmed=True)
    portable = tmp_path / "portable"
    digest = package(portable, "portable")
    with pytest.raises(ValueError, match="edition differs"):
        s.install_standard_package(portable, tmp_path / "bad", digest, confirmed=True)

def test_normal_install_root_can_be_reused_after_unregistration(tmp_path):
    root, digest, receipt = installed(tmp_path)
    s.uninstall_standard_application(root, confirmed=True)
    assert s.finish_standard_removal(root)
    assert not root.exists()
    s.install_standard_package(tmp_path / "source", root, digest, confirmed=True)
    assert (root / "GAM.exe").exists()


def test_final_removal_retains_any_unrelated_game(tmp_path):
    root, digest, receipt = installed(tmp_path)
    (root / "keep.iso").write_bytes(b"game")
    s.uninstall_standard_application(root, confirmed=True)
    assert not s.finish_standard_removal(root)
    assert (root / "keep.iso").read_bytes() == b"game"


def test_owner_observed_empty_session_residue_allows_reinstall(tmp_path):
    root,digest,_=installed(tmp_path)
    (root/".gam-session-blupphdn"/"Microsoft"/"Windows"/"Caches").mkdir(parents=True)
    (root/".gam-session-abcdef12").mkdir()
    assert s.uninstall_standard_application(root,confirmed=True)==()
    assert s.finish_standard_removal(root)
    assert not root.exists()
    s.install_standard_package(tmp_path/"source",root,digest,confirmed=True)
    assert (root/"GAM.exe").exists()


def test_session_cleanup_preserves_every_unknown_or_nonempty_item(tmp_path):
    root,_,_=installed(tmp_path)
    content=root/".gam-session-abcdef12"/"Microsoft"/"Windows"/"Caches"
    content.mkdir(parents=True)
    game=content/"actual-game.iso"
    game.write_bytes(b"game")
    unknown=root/".gam-session-xyzw1234"/"unrecognized"
    unknown.mkdir(parents=True)
    similar=root/".gam-session-user-owned"
    similar.mkdir()
    retained=s.uninstall_standard_application(root,confirmed=True)
    assert set(retained)=={".gam-session-abcdef12",".gam-session-xyzw1234",".gam-session-user-owned"}
    assert not s.finish_standard_removal(root)
    assert game.read_bytes()==b"game" and unknown.is_dir() and similar.is_dir()


def test_session_cleanup_rejects_linked_cache_directory(tmp_path):
    root,_,_=installed(tmp_path)
    outside=tmp_path/"outside"
    outside.mkdir()
    session=root/".gam-session-abcdef12"
    session.mkdir()
    try:
        (session/"Microsoft").symlink_to(outside,target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlink creation not available")
    assert s.uninstall_standard_application(root,confirmed=True)==(session.name,)
    assert not s.finish_standard_removal(root)
    assert outside.is_dir() and (session/"Microsoft").is_symlink()
