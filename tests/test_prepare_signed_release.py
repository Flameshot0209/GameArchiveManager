"""Local release signing exercise with disposable keys and fixture packages."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
import zipfile

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from game_archive_manager.core.release_channel import github_release_channels
from game_archive_manager.core.signed_updates import stage_release, unpack_verified_update
from test_package_maintenance import package
from tools.prepare_signed_release import prepare_release


@pytest.mark.parametrize("edition", ["standard", "portable"])
def test_local_signed_release_excludes_user_data_and_matches_unpack(tmp_path, edition):
    source = tmp_path / "source"
    target = tmp_path / "release"
    manifest = package(source, "new", cmd=edition == "portable", edition=edition)
    (source / "GAM-data").mkdir()
    (source / "GAM-data" / "keep.bin").write_bytes(b"private")
    (source / "unrelated-game.bin").write_bytes(b"archive")
    key = Ed25519PrivateKey.generate()
    from game_archive_manager.core.portable_bootstrap import runtime_version
    channel = github_release_channels("owner/GAM", key.public_key().public_bytes_raw())[edition]
    asset_url = channel.github_asset_url(runtime_version(source / "app/site"))
    kwargs = dict(edition=edition, current="1.0.0", asset_url=asset_url,
                  expires=(datetime.now(timezone.utc)+timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                  channel=channel, private_key=key)
    with pytest.raises(PermissionError):
        prepare_release(source,target,manifest,**kwargs)
    with pytest.raises(ValueError, match="Signing key"):
        prepare_release(source,target,manifest,**dict(kwargs,private_key=Ed25519PrivateKey.generate()),confirmed=True)
    with pytest.raises(ValueError, match="edition differs"):
        prepare_release(source,target,manifest,**dict(kwargs,edition="standard" if edition=="portable" else "portable"),confirmed=True)
    assert not target.exists()
    asset, feed, release = prepare_release(source,target,manifest,**kwargs,confirmed=True)
    assert channel.verify(feed.read_bytes(),current="1.0.0",edition=edition)==release
    assert release.sha256==sha256(asset.read_bytes()).hexdigest()
    with zipfile.ZipFile(asset) as archive:
        assert all(not entry.startswith("GAM-data") and "unrelated-game" not in entry for entry in archive.namelist())
    stage = tmp_path/"stage"
    stage.mkdir()
    trust = dict(public_key=channel.public_key,current="1.0.0",edition=edition,permits=channel.permits_asset)
    staged = stage_release(stage,release,**trust,confirmed=True,open_source=lambda *a,**k:asset.open("rb"))
    candidate = unpack_verified_update(staged,**trust)
    assert (candidate/"GAM.exe").read_text()=="new"
    assert not (candidate/"GAM-data").exists()
    assert (source/"GAM-data"/"keep.bin").read_bytes()==b"private"
    assert (source/"unrelated-game.bin").read_bytes()==b"archive"


def test_cli_uses_bundled_github_trust_without_network(tmp_path, monkeypatch):
    from cryptography.hazmat.primitives.serialization import Encoding, PrivateFormat, NoEncryption
    from tools import prepare_signed_release as tool
    source = tmp_path / "source"
    manifest = package(source, "new", edition="portable")
    key = Ed25519PrivateKey.generate()
    keyfile = tmp_path / "fixture-key.pem"
    keyfile.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    target = tmp_path / "release"
    args = ["--source", str(source), "--destination", str(target), "--key", str(keyfile),
            "--manifest-sha", manifest, "--current", "1.0.0", "--edition", "portable",
            "--expires", (datetime.now(timezone.utc)+timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "--github-channel", "--confirmed"]
    monkeypatch.setattr(tool, "BUNDLED_CHANNELS", {})
    with pytest.raises(SystemExit):
        tool.main(args)
    assert not target.exists()
    channels = github_release_channels("owner/GAM", key.public_key().public_bytes_raw())
    monkeypatch.setattr(tool, "BUNDLED_CHANNELS", channels)
    with pytest.raises(SystemExit):
        tool.main(args + ["--asset-url", "https://example.invalid/untrusted.zip"])
    assert not target.exists()
    assert tool.main(args) == 0
    feed = target / "latest-portable.json"
    release = channels["portable"].verify(feed.read_bytes(), current="1.0.0", edition="portable")
    assert release.url == "https://github.com/owner/GAM/releases/download/v1.1.0/GAM-portable-1.1.0.zip"
    assert (target / "GAM-portable-1.1.0.zip").is_file()
