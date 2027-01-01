import base64
from datetime import datetime, timezone
from hashlib import sha256
import json
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from game_archive_manager.core.portable_bootstrap import canonical
from game_archive_manager.core.release_channel import ReleaseChannel
from game_archive_manager.library.authorized_transport import AccessRule


def test_release_channel_authenticates_envelope_and_edition():
    key = Ed25519PrivateKey.generate()
    host = "https://example.invalid/releases/"
    channel = ReleaseChannel(host+"latest.json", host+"notes", key.public_key().public_bytes_raw(),
                             (AccessRule("example.invalid","/releases/","fixture"),))
    raw = canonical({"format":1,"application":"Game Archive Manager","version":"1.1.0","edition":"standard",
                     "url":host+"gam.zip","size":1,"sha256":sha256(b"x").hexdigest(),
                     "runtime_manifest_sha256":"a"*64,"expires":"2027-01-01T00:00:00Z"})
    def envelope(payload, signature):
        return json.dumps({"manifest":base64.b64encode(payload).decode(),"signature":base64.b64encode(signature).decode()}).encode()
    data = envelope(raw,key.sign(raw))
    now = datetime(2026,12,25,tzinfo=timezone.utc)
    assert channel.verify(data,current="1.0.0",edition="standard",now=now).version=="1.1.0"
    with pytest.raises(ValueError):
        channel.verify(data,current="1.0.0",edition="portable",now=now)
    with pytest.raises(ValueError):
        channel.verify(envelope(raw.replace(b"1.1.0",b"1.2.0"),key.sign(raw)),current="1.0.0",edition="standard",now=now)
    assert not channel.permits("https://example.invalid/other/gam.zip")


def test_unprovisioned_channel_stays_offline():
    from PySide6.QtWidgets import QApplication
    from game_archive_manager.startup import SignedUpdateChecker, UpdateResult
    app=QApplication.instance() or QApplication([])
    checker=SignedUpdateChecker(edition="portable")
    results=[]
    checker.finished.connect(results.append)
    checker.start()
    assert results==[UpdateResult("unavailable")]
    assert checker._reply is None


def test_signed_github_release_download_allows_only_one_explicit_cdn_hop():
    from email.message import Message
    from io import BytesIO
    from urllib.error import HTTPError
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from game_archive_manager.core.release_channel import ReleaseChannel
    from game_archive_manager.library.authorized_transport import AccessRule
    key = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
    origin = "https://github.com/example/gam/releases/download/v1.1.0/update.zip"
    cdn = "https://release-assets.githubusercontent.com/github-production-release-asset-2e65be/123/abc-uuid?sig=fixture"
    rules = (AccessRule("example.invalid", "/", "synthetic"), AccessRule("github.com", "/example/gam/releases/", "synthetic"))
    channel = ReleaseChannel("https://example.invalid/latest.json", "https://example.invalid/notes", key, rules,
                             github_release_redirects=True)
    class Response(BytesIO):
        def __init__(self, url, data=b"update", length="6"):
            super().__init__(data)
            self.url = url
            self.headers = Message()
            self.headers["Content-Length"] = length
        def geturl(self):
            return self.url
    class Opener:
        def __init__(self, target=cdn, *, second=False, length="6"):
            self.target, self.second, self.length, self.requests = target, second, length, []
        def open(self, request, *, timeout):
            self.requests.append(request)
            assert not request.has_header("Authorization") and not request.has_header("Cookie")
            url = request.full_url
            if len(self.requests) == 1 or self.second:
                headers = Message()
                headers["Location"] = self.target
                raise HTTPError(url, 302, "Found", headers, BytesIO())
            return Response(url, length=self.length)
    good = Opener()
    with channel.open_asset(origin, max_bytes=6, opener=good) as stream:
        assert stream.read() == b"update"
    assert [req.full_url for req in good.requests] == [origin, cdn]
    import pytest
    for target in (cdn.replace("https:", "http:"), cdn.replace("release-assets.githubusercontent.com", "example.invalid"),
                   cdn.replace("release-assets.githubusercontent.com", "release-assets.githubusercontent.com:443"),
                   cdn.replace("/123/", "/../"), cdn + "#fragment", cdn.replace("?sig=fixture", "")):
        refused = Opener(target)
        with pytest.raises(ValueError, match="outside"):
            channel.open_asset(origin, max_bytes=6, opener=refused)
        assert len(refused.requests) == 1
    for opener in (Opener(second=True), Opener(length="7")):
        with pytest.raises(ValueError):
            channel.open_asset(origin, max_bytes=6, opener=opener)
    direct = ReleaseChannel("https://example.invalid/latest.json", "https://example.invalid/notes", key, rules)
    with pytest.raises(HTTPError):
        direct.open_asset(origin, max_bytes=6, opener=Opener())
    # The game/artwork transport is not modified or given this exception.
    from game_archive_manager.library.authorized_transport import AuthorizedHTTPS
    with pytest.raises(HTTPError):
        AuthorizedHTTPS(rules, opener=Opener()).open(origin, max_bytes=6)


def test_background_update_uses_channel_transport_and_stages_without_closing(tmp_path, monkeypatch):
    from datetime import timedelta
    from io import BytesIO
    from time import monotonic
    from PySide6.QtWidgets import QApplication, QMainWindow, QMessageBox
    from PySide6.QtTest import QTest
    from game_archive_manager.core.release_channel import BUNDLED_CHANNELS
    from game_archive_manager.update_download import UpdateDownload
    app = QApplication.instance() or QApplication([])
    key = Ed25519PrivateKey.generate()
    host = "https://example.invalid/releases/"
    channel = ReleaseChannel(host + "latest.json", host + "notes", key.public_key().public_bytes_raw(),
                             (AccessRule("example.invalid", "/releases/", "fixture"),))
    payload = b"synthetic signed download"
    now = datetime.now(timezone.utc)
    raw = canonical({"format": 1, "application": "Game Archive Manager", "version": "1.1.0",
                     "edition": "portable", "url": host + "update.zip", "size": len(payload),
                     "sha256": sha256(payload).hexdigest(), "runtime_manifest_sha256": "a"*64,
                     "expires": (now+timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")})
    envelope = json.dumps({"manifest": base64.b64encode(raw).decode(),
                           "signature": base64.b64encode(key.sign(raw)).decode()}).encode()
    release = channel.verify(envelope, current="0.1.0", edition="portable")
    calls = []
    def opened(self, url, *, max_bytes):
        calls.append((self, url, max_bytes))
        return BytesIO(payload)
    monkeypatch.setattr(ReleaseChannel, "open_asset", opened)
    monkeypatch.setitem(BUNDLED_CHANNELS, "portable", channel)
    monkeypatch.setattr(QMessageBox, "open", lambda self: None)
    window = QMainWindow()
    window.show()
    download = UpdateDownload(window, tmp_path, "portable")
    download.begin(release)
    deadline = monotonic() + 5
    while download.payload is None and monotonic() < deadline:
        QTest.qWait(50)
    try:
        assert download.payload is not None and download.payload.read_bytes() == payload
        assert calls == [(channel, release.url, release.size)]
        assert window.isVisible()
        assert "install after GAM closes" in window.statusBar().currentMessage()
    finally:
        window.close()


@pytest.mark.parametrize("edition", ["standard", "portable"])
def test_bundled_github_channel_has_fixed_trust_and_asset_scope(edition):
    from game_archive_manager.core.release_channel import github_release_channels
    key = Ed25519PrivateKey.generate()
    channels = github_release_channels("owner/GAM", key.public_key().public_bytes_raw())
    channel = channels[edition]
    assert channel.manifest_url == f"https://raw.githubusercontent.com/owner/GAM/release-channel/latest-{edition}.json"
    assert channel.notes_url == "https://github.com/owner/GAM/releases"
    assert channel.github_release_redirects
    url = channel.github_asset_url("1.2.3")
    assert url == f"https://github.com/owner/GAM/releases/download/v1.2.3/GAM-{edition}-1.2.3.zip"
    assert channel.permits_asset(url)
    other = "portable" if edition == "standard" else "standard"
    for bad in (channel.manifest_url, channel.notes_url, url.replace("/owner/", "/different/"),
                url.replace("GAM-"+edition, "GAM-"+other), url.replace("v1.2.3", "v1.2.4"),
                url + "?token=abc", url.replace("GAM-", "GAM%2D")):
        assert not channel.permits_asset(bad)
    def envelope(version, asset):
        raw = canonical({"format":1,"application":"Game Archive Manager","version":version,
                         "edition":edition,"url":asset,"size":1,"sha256":"b"*64,
                         "runtime_manifest_sha256":"a"*64,"expires":"2028-01-01T00:00:00Z"})
        return canonical({"manifest":base64.b64encode(raw).decode(),
                          "signature":base64.b64encode(key.sign(raw)).decode()})
    now = datetime(2026,12,29,tzinfo=timezone.utc)
    assert channel.verify(envelope("1.2.3",url), current="1.0.0", edition=edition, now=now).version == "1.2.3"
    with pytest.raises(ValueError):
        channel.verify(envelope("1.2.4",url), current="1.0.0", edition=edition, now=now)
    with pytest.raises(ValueError):
        channel.verify(envelope("1.2.3",channel.manifest_url), current="1.0.0", edition=edition, now=now)
    for repository in ("../GAM", "owner/../", "owner/..", "owner/game?x", "owner/GAM#x"):
        with pytest.raises(ValueError):
            github_release_channels(repository, key.public_key().public_bytes_raw())

@pytest.mark.parametrize("responses, expected, attempts", [
    ([(503, b""), (200, "signed")], "available", 2),
    ([(200, b"{}")], "unavailable", 1),
    ([(404, b"")], "unavailable", 1),
    ([(503, b""), (503, b"")], "unavailable", 2),
    ([(200, "current")], "current", 1),
])
def test_signed_workspace_check_retry_and_authentication(qtbot, monkeypatch, responses, expected, attempts):
    from datetime import timedelta
    from PySide6.QtCore import QObject, Signal, QTimer, QByteArray
    from PySide6.QtNetwork import QNetworkReply, QNetworkRequest
    from game_archive_manager import startup
    key = Ed25519PrivateKey.generate()
    host = "https://example.invalid/releases/"
    channel = ReleaseChannel(host+"latest.json", host+"notes", key.public_key().public_bytes_raw(),
                             (AccessRule("example.invalid", "/releases/", "fixture"),))
    def signed(version):
        raw = canonical({"format":1,"application":"Game Archive Manager","version":version,
                         "edition":"standard","url":host+"gam.zip","size":1,
                         "sha256":sha256(b"x").hexdigest(),"runtime_manifest_sha256":"a"*64,
                         "expires":(datetime.now(timezone.utc)+timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")})
        return json.dumps({"manifest":base64.b64encode(raw).decode(),"signature":base64.b64encode(key.sign(raw)).decode()}).encode()
    class Reply(QObject):
        readyRead = Signal()
        finished = Signal()
        def __init__(self, status, data):
            super().__init__()
            self.status, self.data, self.running = status, data, True
            QTimer.singleShot(0, self.finish)
        def finish(self):
            if self.running:
                self.running = False
                self.finished.emit()
        def setReadBufferSize(self, size): pass
        def readAll(self):
            result, self.data = self.data, b""
            return QByteArray(result)
        def attribute(self, key): return self.status
        def error(self): return QNetworkReply.NetworkError.NoError
        def isRunning(self): return self.running
        def abort(self): self.running = False
    class Manager:
        def get(self, req):
            status, data = pending.pop(0)
            assert req.attribute(QNetworkRequest.Attribute.CacheLoadControlAttribute) == QNetworkRequest.CacheLoadControl.AlwaysNetwork
            return Reply(status, signed("1.1.0") if data == "signed" else signed("1.0.0") if data == "current" else data)
    pending = list(responses)
    monkeypatch.setattr(startup,"__version__","1.0.0")
    monkeypatch.setattr(startup,"SIGNED_UPDATE_RETRY_MS",1)
    checker = startup.SignedUpdateChecker(edition="standard",channel=channel)
    checker._manager = Manager()
    with qtbot.waitSignal(checker.finished, timeout=2000) as result:
        checker.start()
    assert result.args[0].status == expected
    assert checker.attempts == attempts
    assert not pending
    assert checker._reply is None
    assert not checker._retry_timer.isActive()
