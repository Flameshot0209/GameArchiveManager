"""Sign, retrieve and create same-version Portable media from isolated fixtures."""
from datetime import datetime, timedelta, timezone
from email.message import Message
from hashlib import sha256
from io import BytesIO
from urllib.error import HTTPError
import json
from pathlib import Path
import os
import shutil

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from game_archive_manager.core.portable_bootstrap import canonical, inventory
from game_archive_manager.core.portable_companion import companion_urls, fetch_companion, verify_companion, create_portable
from game_archive_manager.core.release_channel import github_release_channels
from game_archive_manager.application_startup import initialize_library
from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.library.database import LibraryDatabase
from tools.prepare_signed_release import prepare_release, prepare_portable_companion
from test_package_maintenance import package


class Response(BytesIO):
    def __init__(self, url, data):
        super().__init__(data)
        self.url = url
        self.headers = Message()
        self.headers["Content-Length"] = str(len(data))
        self.status = 200
    def geturl(self):
        return self.url


class Opener:
    def __init__(self, files):
        self.files, self.requests = files, []
    def open(self, request, *, timeout):
        url = request.full_url
        self.requests.append(url)
        assert not request.has_header("Authorization")
        if url not in self.files:
            raise HTTPError(url, 404, "Fixture missing", Message(), BytesIO())
        return Response(url, self.files[url])


@pytest.mark.skipif(os.name != "nt", reason="native standalone setup compiler required")
def test_verified_companion_build_create_fresh_clone_and_refuse_tampering(tmp_path):
    source = tmp_path / "portable-source"
    standard = tmp_path / "standard-source"
    portable_manifest = package(source, "new", edition="portable")
    package(standard, "new", edition="standard", cmd=False)
    icon = standard / "app/site/game_archive_manager/assets/branding/app_icon.ico"
    icon.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(Path(__file__).resolve().parents[1] / "src/game_archive_manager/assets/branding/app_icon.ico", icon)
    manifest_path = standard / "portable-manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["site"] = inventory(standard/"app/site")
    manifest_path.write_bytes(canonical(manifest))
    standard_manifest = sha256(manifest_path.read_bytes()).hexdigest()
    key = Ed25519PrivateKey.generate()
    channel = github_release_channels("owner/GAM", key.public_key().public_bytes_raw())["portable"]
    version = "1.1.0"
    feed_url, zip_url, setup_url = companion_urls(channel, version)
    archive, _, release = prepare_release(source, tmp_path / "release", portable_manifest, edition="portable",
        current="1.0.0", asset_url=zip_url,
        expires=(datetime.now(timezone.utc)+timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        channel=channel, private_key=key, confirmed=True)
    setup, descriptor, companion = prepare_portable_companion(archive, release, standard, standard_manifest,
        channel=channel, private_key=key, confirmed=True)
    files = {feed_url:descriptor.read_bytes(), zip_url:archive.read_bytes(), setup_url:setup.read_bytes()}
    opener = Opener(files)
    assert fetch_companion(channel, current=version, opener=opener) == companion
    with pytest.raises(ValueError):
        verify_companion(descriptor.read_bytes(), channel, current="1.0.0")
    with pytest.raises(ValueError):
        channel.verify(descriptor.read_bytes(), current="1.0.0", edition="portable")
    with pytest.raises(ValueError):
        channel.verify((archive.parent/"latest-portable.json").read_bytes(), current=version, edition="portable")
    fresh = create_portable(tmp_path/"fresh", companion, channel, current=version, opener=opener, confirmed=True)
    assert (fresh/"GAM Setup.exe").read_bytes() == setup.read_bytes()
    assert not (fresh/"GAM-data").exists()
    data = tmp_path/"standard-data"
    data.mkdir()
    layout = ApplicationLayout.standard(data, create=True)
    initialize_library(layout)
    LibraryDatabase(layout.library_database()).create_game("Fixture", "PS2")
    before = layout.library_database().read_bytes()
    cloned = create_portable(tmp_path/"cloned", companion, channel, current=version, source=data,
                             opener=opener, confirmed=True)
    assert ApplicationLayout.portable(cloned).library_database().read_bytes() == before
    assert layout.library_database().read_bytes() == before
    with pytest.raises(FileExistsError):
        create_portable(fresh, companion, channel, current=version, opener=opener, confirmed=True)
    bad = dict(files, **{setup_url: files[setup_url][:-1]+bytes([files[setup_url][-1]^1])})
    with pytest.raises(RuntimeError, match="signed bytes"):
        create_portable(tmp_path/"bad", companion, channel, current=version, opener=Opener(bad), confirmed=True)
    assert not (tmp_path/"bad").exists()
    assert set(opener.requests) == {feed_url,zip_url,setup_url}
    old_feed, _, _ = companion_urls(channel, "1.0.0")
    latest_files = {**files, channel.manifest_url: (archive.parent/"latest-portable.json").read_bytes()}
    fallback = Opener(latest_files)
    assert fetch_companion(channel, current="1.0.0", opener=fallback) == companion
    assert fallback.requests == [old_feed, channel.manifest_url, feed_url]
    newer = create_portable(tmp_path/"newer", companion, channel, current="1.0.0", opener=fallback,
                            confirmed=True)
    assert (newer/"GAM Setup.exe").read_bytes() == setup.read_bytes()
    with pytest.raises(ValueError, match="older"):
        create_portable(tmp_path/"older", companion, channel, current="1.2.0", opener=fallback,
                        confirmed=True)
    wrong = Opener({**latest_files, old_feed: b"{}"})
    with pytest.raises(ValueError):
        fetch_companion(channel, current="1.0.0", opener=wrong)
    assert wrong.requests == [old_feed]
    wrong = Opener({**latest_files, channel.manifest_url: b"{}"})
    with pytest.raises(ValueError):
        fetch_companion(channel, current="1.0.0", opener=wrong)
    assert wrong.requests == [old_feed, channel.manifest_url]

def test_actual_standard_entrypoint_closes_and_releases_source_before_creation(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    from PySide6.QtCore import QTimer
    from game_archive_manager import application_startup, portable_creation
    from game_archive_manager.app import MainWindow
    from game_archive_manager.core.portable_bootstrap import package_use_lock
    app = QApplication.instance() or QApplication([])
    key = Ed25519PrivateKey.generate()
    monkeypatch.setattr(portable_creation, "BUNDLED_CHANNELS",
                        github_release_channels("owner/GAM", key.public_key().public_bytes_raw()))
    data = tmp_path/"standard"
    data.mkdir()
    target = tmp_path/"portable"
    received, failures = [], []
    def fake_create(request, source, *, runtime_root):
        with package_use_lock(source, state=True):
            received.append((request, source))
    monkeypatch.setattr(portable_creation, "run_portable_creation", fake_create)
    def ready():
        def request():
            try:
                window = next(w for w in app.topLevelWidgets() if isinstance(w, MainWindow) and w.isVisible())
                connected = window.application_library_view.connected_panel
                assert connected.portable_creation_button is not None
                connected.portable_creation_button.click()
                panel = connected.portable_creation_panel
                assert panel.create.isEnabled()
                panel.target.setText(str(target))
                panel.clone.setChecked(True)
                panel.create.click()
                assert window.portable_creation_request == portable_creation.CreationRequest(target, True)
            except Exception as exc:
                failures.append(exc)
                app.exit(1)
        QTimer.singleShot(0, request)
    assert application_startup.main(["--standard-data", str(data), "--qualification"], ready_callback=ready) == 0, failures
    assert not failures
    assert received == [(portable_creation.CreationRequest(target, True), data)]


def test_creation_progress_dialog_runs_until_worker_result(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication, QDialog, QPushButton
    from PySide6.QtCore import QTimer
    from game_archive_manager import portable_creation
    from game_archive_manager.core import portable_companion
    app = QApplication.instance() or QApplication([])
    channel = github_release_channels("owner/GAM", Ed25519PrivateKey.generate().public_key().public_bytes_raw())
    monkeypatch.setattr(portable_creation, "BUNDLED_CHANNELS", channel)
    calls = []
    monkeypatch.setattr(portable_companion, "fetch_companion", lambda *a, **k: "fixture")
    def create(target, evidence, channel, **kwargs):
        calls.append((target, evidence, kwargs))
        return target
    monkeypatch.setattr(portable_companion, "create_portable", create)
    timer = QTimer()
    timer.setInterval(50)
    def close_ready():
        for window in app.topLevelWidgets():
            if isinstance(window, QDialog) and window.isVisible():
                for button in window.findChildren(QPushButton):
                    if button.text() == "Close" and button.isEnabled():
                        button.click()
    timer.timeout.connect(close_ready)
    timer.start()
    try:
        portable_creation.run_portable_creation(portable_creation.CreationRequest(tmp_path/"new", False), tmp_path)
    finally:
        timer.stop()
    assert calls and calls[0][2]["source"] is None
