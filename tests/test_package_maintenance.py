"""Synthetic installed package replacement and crash rollback."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import zipfile

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from game_archive_manager.core import package_maintenance as m
from game_archive_manager.core.portable_bootstrap import canonical, inventory, verify_payload, package_use_lock
from game_archive_manager.core.signed_updates import verify_release, stage_release


def version_fixture(site, version):
    pkg = site / "game_archive_manager"
    pkg.mkdir()
    (pkg / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    dist = site / f"game_archive_manager-{version}.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text(
        f"Metadata-Version: 2.4\nName: game-archive-manager\nVersion: {version}\n", encoding="utf-8")


def package(root, version, cmd=True, *, edition=None, legacy=False):
    site, python = root / "app/site", root / "app/python"
    site.mkdir(parents=True)
    python.mkdir()
    (site / "module.py").write_text(version)
    runtime = "1.1.0" if version == "new" else "1.0.0"
    version_fixture(site, runtime)
    (python / "python.exe").write_bytes(b"synthetic interpreter")
    (root / "GAM.exe").write_text(version)
    (root / "Launch-GAM.py").write_text(version)
    if cmd:
        (root / "Launch-GAM.cmd").write_text(version)
    manifest = {"format": 1, "source_sha": "a"*40, "site": inventory(site), "python": inventory(python)}
    if not legacy:
        manifest.update(format=2, edition=edition or ("portable" if cmd else "standard"), version=runtime)
    raw = canonical(manifest)
    (root / "portable-manifest.json").write_bytes(raw)
    return sha256(raw).hexdigest()


def fixture(tmp_path, edition='portable', *, legacy_old=False):
    root, new, stage = (tmp_path / p for p in ("installed", "next", "downloads"))
    stage.mkdir()
    if edition == "standard":
        from game_archive_manager.core.standard_installation import install_standard_package
        source = tmp_path / "standard-source"
        old = package(source, "old", cmd=False, legacy=legacy_old)
        install_standard_package(source, root, old, confirmed=True)
    else:
        old = package(root, "old", legacy=legacy_old)
    digest = package(new, "new", cmd=False, edition=edition)
    data = root / "GAM-data"
    data.mkdir()
    (data / "private-game.zip").write_bytes(b"irreplaceable collection")
    (root / "external.rom").write_bytes(b"unrelated game")
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for p in new.rglob("*"):
            if p.is_file():
                archive.write(p, p.relative_to(new).as_posix())
    payload = buffer.getvalue()
    key = Ed25519PrivateKey.generate()
    now = datetime.now(timezone.utc)
    raw = canonical({"format": 1, "application": "Game Archive Manager", "version": "1.1.0",
                     "edition": edition, "url": "https://fixture.invalid/update.zip",
                     "sha256": sha256(payload).hexdigest(), "size": len(payload),
                     "runtime_manifest_sha256": digest, "expires": (now + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")})
    trust = dict(public_key=key.public_key().public_bytes_raw(), current="1.0.0", edition=edition,
                 permits=lambda u: u == "https://fixture.invalid/update.zip",
                 now=now)
    release = verify_release(raw, key.sign(raw), **trust)
    staged = stage_release(stage, release, **trust, confirmed=True,
                           open_source=lambda *a, **k: BytesIO(payload))
    return root, old, digest, staged, trust


def preserved(root):
    assert (root / "GAM-data/private-game.zip").read_bytes() == b"irreplaceable collection"
    assert (root / "external.rom").read_bytes() == b"unrelated game"


def test_signed_update_preserves_games_and_rolls_back(tmp_path):
    root, old, new, staged, trust = fixture(tmp_path)
    with package_use_lock(root):
        with pytest.raises(RuntimeError, match="already running"):
            m.apply_signed_update(root, old, staged, confirmed=True, **trust)
    assert m.apply_signed_update(root, old, staged, confirmed=True, **trust) == "1.1.0"
    verify_payload(root, new)
    preserved(root)
    assert not (root / "Launch-GAM.cmd").exists()
    assert m.rollback_package_update(root, confirmed=True) == old
    assert m.rollback_package_update(root, confirmed=True) == old
    verify_payload(root, old)
    preserved(root)
    assert (root / "GAM.exe").read_text() == "old"
    assert (root / "Launch-GAM.cmd").read_text() == "old"


@pytest.mark.parametrize("after", range(1,10))
def test_recover_interruption_at_each_component_move(tmp_path, monkeypatch, after):
    root, old, new, staged, trust = fixture(tmp_path)
    move = m._move
    count = 0
    def interrupt(source, destination):
        nonlocal count
        move(source, destination)
        count += 1
        if count == after:
            raise KeyboardInterrupt("simulated power loss")
    monkeypatch.setattr(m, "_move", interrupt)
    with pytest.raises(KeyboardInterrupt):
        m.apply_signed_update(root, old, staged, confirmed=True, **trust)
    monkeypatch.setattr(m, "_move", move)
    assert m.rollback_package_update(root, confirmed=True) == old
    verify_payload(root, old)
    preserved(root)


def test_update_refuses_unknown_runtime_content(tmp_path):
    root, old, new, staged, trust = fixture(tmp_path)
    (root / "app/other.rom").write_bytes(b"not owned")
    with pytest.raises(ValueError, match="Unexpected data"):
        m.apply_signed_update(root, old, staged, confirmed=True, **trust)
    assert (root / "app/other.rom").read_bytes() == b"not owned"
    preserved(root)

def test_successful_real_workspace_receipt_allows_next_update_without_game_changes(tmp_path):
    root, old, new, staged, trust = fixture(tmp_path)
    m.apply_signed_update(root, old, staged, confirmed=True, **trust)
    with pytest.raises(FileNotFoundError):
        m.finalize_package_update(root, confirmed_success=True)
    with package_use_lock(root):
        assert not m.mark_runtime_ready(root, old)
        assert m.mark_runtime_ready(root, new)
        assert m.mark_runtime_ready(root, new)
        with pytest.raises(RuntimeError, match="already running"):
            m.finalize_package_update(root, confirmed_success=True)
    assert m.finalize_package_update(root, confirmed_success=True) == new
    verify_payload(root, new)
    preserved(root)
    assert not (root / "GAM-maintenance").exists()
    assert not tuple(root.glob("GAM-maintenance-retired-*"))

def test_standard_update_finalization_refreshes_uninstall_ownership(tmp_path, monkeypatch):
    from uuid import uuid4
    from game_archive_manager.core import windows_registration
    monkeypatch.setattr(windows_registration, "_KEY", r"Software\\GAM-Qualification-" + uuid4().hex)
    from game_archive_manager.core.standard_installation import uninstall_standard_application
    root, old, new, staged, trust = fixture(tmp_path, "standard")
    m.apply_signed_update(root, old, staged, confirmed=True, **trust)
    with package_use_lock(root):
        assert m.mark_runtime_ready(root,new)
    assert m.finalize_package_update(root,confirmed_success=True)==new
    assert uninstall_standard_application(root,confirmed=True)==("GAM-data","external.rom")
    preserved(root)

def test_independent_recovery_retires_rolled_back_transaction(tmp_path):
    root, old, new, staged, trust = fixture(tmp_path)
    m.apply_signed_update(root, old, staged, confirmed=True, **trust)
    assert "restored" in m.recover_package_update(root,confirmed=True)
    verify_payload(root,old)
    preserved(root)
    assert not (root / "GAM-maintenance").exists()
    assert len(tuple(root.glob("GAM-rollback-evidence-*")))==1

def test_successful_signed_update_stage_cleanup_excludes_unrelated_bytes(tmp_path):
    from game_archive_manager.core.signed_updates import verify_release, cleanup_verified_stage
    root,old,new,staged,trust=fixture(tmp_path)
    release=verify_release((staged.parent/"release.json").read_bytes(),(staged.parent/"release.sig").read_bytes(),**trust)
    m.apply_signed_update(root,old,staged,confirmed=True,**trust)
    with package_use_lock(root):
        m.mark_runtime_ready(root,new)
    m.finalize_package_update(root,confirmed_success=True)
    unknown=staged.parent/"candidate"/"game.iso"
    unknown.write_bytes(b"irreplaceable")
    clean_trust={k:v for k,v in trust.items() if k!="now"}
    with pytest.raises(ValueError,match="Unknown"):
        cleanup_verified_stage(staged,release,confirmed=True,**clean_trust)
    assert unknown.read_bytes()==b"irreplaceable"
    unknown.unlink()
    cleanup_verified_stage(staged,release,confirmed=True,**clean_trust)
    assert not staged.parent.exists()
    preserved(root)



@pytest.mark.parametrize("mode", ["success", "spawn_error", "early_exit", "failed_after_ready", "invalid_stage"])
def test_signed_detached_relaunch_lifecycle(tmp_path, monkeypatch, mode):
    # Exercise actual signature verification, staged ZIP replacement, readiness,
    # finalization, cleanup and rollback. Only the OS child is synthetic.
    from types import SimpleNamespace
    from game_archive_manager.core import maintenance_worker as worker
    from game_archive_manager.core.release_channel import BUNDLED_CHANNELS
    root, old, new, staged, trust = fixture(tmp_path)
    monkeypatch.setitem(BUNDLED_CHANNELS, "portable",
                        SimpleNamespace(public_key=trust["public_key"], permits_asset=trust["permits"]))
    launches = []
    class Child:
        def poll(self):
            return 1 if mode == "early_exit" else None
        def wait(self):
            return 1 if mode == "failed_after_ready" else 0
    def launch(args, *, cwd):
        assert args == [str(root / "GAM.exe")] and cwd == root
        launches.append((root / "GAM.exe").read_text())
        if len(launches) == 2 or mode == "invalid_stage":
            verify_payload(root, old)
            return Child()
        verify_payload(root, new)
        if mode == "spawn_error":
            raise OSError("synthetic launcher failure")
        if mode in ("success", "failed_after_ready"):
            with package_use_lock(root):
                assert m.mark_runtime_ready(root, new)
        return Child()
    monkeypatch.setattr(worker.subprocess, "Popen", launch)
    if mode == "invalid_stage":
        # Corrupt the staged payload only; the previous package must reopen
        # without any attempt to run a candidate or change the library.
        with staged.open("ab") as f:
            f.write(b"modified")
        with pytest.raises(RuntimeError, match="previous package retained and reopened"):
            worker._apply_and_relaunch(root, staged, "portable", old)
        assert launches == ["old"]
        verify_payload(root, old)
        assert staged.exists()
    elif mode == "success":
        worker._apply_and_relaunch(root, staged, "portable", old)
        verify_payload(root, new)
        assert launches == ["new"]
        assert not staged.parent.exists()
    else:
        with pytest.raises(RuntimeError, match="previous package restored"):
            worker._apply_and_relaunch(root, staged, "portable", old)
        verify_payload(root, old)
        assert launches == ["new", "old"]
        assert staged.is_file()
    assert not (root / "GAM-maintenance").exists()
    preserved(root)



def test_legacy_installed_package_can_update_to_versioned_manifest(tmp_path):
    root, old, new, staged, trust = fixture(tmp_path, legacy_old=True)
    assert m.apply_signed_update(root, old, staged, confirmed=True, **trust) == "1.1.0"
    verify_payload(root, new, expected_edition="portable", expected_version="1.1.0")
    assert m.rollback_package_update(root, confirmed=True) == old
    verify_payload(root, old)
    preserved(root)
