"""Bundled public signed release channel, never a per-user credential.

A distributor provisions the public key and public endpoints before publishing.
No unsigned tag or remotely supplied key can authorize executable installation.
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import json
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit, unquote
from urllib.request import Request, build_opener

from .signed_updates import verify_release
from ..library.authorized_transport import AccessRule, AuthorizedHTTPS, _NoRedirect, _BoundedResponse


@dataclass(frozen=True)
class ReleaseChannel:
    manifest_url: str
    notes_url: str
    public_key: bytes
    rules: tuple[AccessRule, ...]
    github_release_redirects: bool = False
    github_repository: str | None = None
    github_edition: str | None = None

    def __post_init__(self):
        if (type(self.public_key) is not bytes or len(self.public_key) != 32
                or type(self.github_release_redirects) is not bool
                or not self.rules or not self.permits(self.manifest_url)
                or not self.permits(self.notes_url)):
            raise ValueError("Exact account-independent release trust configuration required")
        if self.github_repository is not None:
            _validate_github_repository(self.github_repository)
            if not self.github_release_redirects or self.github_edition not in ("standard", "portable"):
                raise ValueError("GitHub distribution requires the exact edition")
        elif self.github_edition is not None:
            raise ValueError("GitHub edition requires an approved repository")

    def permits(self, url):
        return any(rule.permits(url) for rule in self.rules)

    def permits_asset(self, url):
        if not self.permits(url):
            return False
        if self.github_repository is None:
            return True
        pattern = (re.escape("https://github.com/" + self.github_repository + "/releases/download/v")
                   + r"(" + _GITHUB_VERSION + r")/GAM-" + self.github_edition + r"-\1\.zip")
        return re.fullmatch(pattern, url) is not None

    def github_asset_url(self, version):
        if self.github_repository is None or not isinstance(version, str) or not re.fullmatch(_GITHUB_VERSION, version):
            raise ValueError("Exact GitHub repository and stable version required")
        return (f"https://github.com/{self.github_repository}/releases/download/v{version}"
                f"/GAM-{self.github_edition}-{version}.zip")

    def open_asset(self, url, *, max_bytes, opener=None):
        """Signed software assets only: optionally one GitHub public CDN hop.

        The acquisition/artwork transport remains strictly redirect-free. The
        signed descriptor independently binds the expected asset bytes and
        length; the redirected URL is neither persisted nor treated as trust.
        """
        if max_bytes <= 0 or not self.permits_asset(url):
            raise ValueError("Release asset is outside the approved channel")
        parts = urlsplit(url)
        if (not self.github_release_redirects or parts.netloc != "github.com"
                or not re.fullmatch(r"/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/releases/download/[^/]+/[^/]+",
                                    unquote(parts.path))):
            return AuthorizedHTTPS(self.rules, opener=opener).open(url, max_bytes=max_bytes)
        opener = opener if opener is not None else build_opener(_NoRedirect())
        headers = {"User-Agent": "GameArchiveManager/1.0", "Accept-Encoding": "identity",
                   "Accept": "application/octet-stream"}
        expected = url
        try:
            response = opener.open(Request(url, headers=headers), timeout=30)
        except HTTPError as error:
            try:
                if error.code != 302 or error.geturl() != url:
                    raise ValueError("Unexpected release asset redirect") from None
                locations = error.headers.get_all("Location", [])
                if len(locations) != 1 or not _github_asset_redirect(locations[0]):
                    raise ValueError("Release asset redirect outside the approved GitHub CDN") from None
                expected = locations[0]
            finally:
                error.close()
            # The same no-redirect opener disallows a second hop. No auth,
            # cookie, referrer, or caller credentials are forwarded.
            try:
                response = opener.open(Request(expected, headers=headers), timeout=30)
            except HTTPError as error:
                error.close()
                raise ValueError("GitHub release asset download unavailable") from None
        try:
            if response.geturl() != expected:
                raise ValueError("Unexpected release asset response URL")
            if getattr(response, "status", 200) != 200 or response.headers.get("Content-Range"):
                raise ValueError("Unexpected partial response to full release request")
            length = response.headers.get("Content-Length")
            size = None if length is None else int(length)
            if size is not None and not 0 < size <= max_bytes:
                raise ValueError("Release asset exceeds the signed size bound")
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise ValueError("Unexpected release asset response encoding")
            return _BoundedResponse(response, max_bytes, size)
        except BaseException:
            response.close()
            raise

    def verify(self, envelope, *, current, edition, now=None):
        if type(envelope) is not bytes or not 0 < len(envelope) <= 32 * 1024:
            raise ValueError("Release envelope exceeds bounds")
        data = json.loads(envelope.decode("ascii"))
        if type(data) is not dict or set(data) != {"manifest", "signature"}:
            raise ValueError("Invalid signed release envelope")
        raw = base64.b64decode(data["manifest"], validate=True)
        signature = base64.b64decode(data["signature"], validate=True)
        release = verify_release(raw, signature, public_key=self.public_key, current=current,
                                 edition=edition, permits=self.permits_asset, now=now)
        if self.github_repository is not None and (edition != self.github_edition
                or release.url != self.github_asset_url(release.version)):
            raise ValueError("Signed release does not match its GitHub edition and version")
        return release


def _github_asset_redirect(url):
    if (type(url) is not str or not 0 < len(url) <= 8192
            or any(ord(c) < 33 or ord(c) == 127 for c in url)):
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (parts.scheme == "https" and parts.netloc == "release-assets.githubusercontent.com"
            and not parts.fragment and bool(parts.query)
            and re.fullmatch(r"/github-production-release-asset(?:-[A-Za-z0-9]+)?/[0-9]+/[A-Za-z0-9_-]+",
                             parts.path) is not None)


_GITHUB_VERSION = r"(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})\.(?:0|[1-9][0-9]{0,8})"


def _validate_github_repository(repository):
    if (not isinstance(repository, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}", repository)
            or repository.split("/")[1] in (".", "..")):
        raise ValueError("Exact public GitHub owner/repository required")


def github_release_channels(repository, public_key):
    """Build both fixed release channels from an independently approved public key.

    Publish signed latest-EDITION.json files on the dedicated release-channel
    branch, after the corresponding versioned ZIP assets exist in Releases.
    Neither an unsigned latest tag nor mutable remote configuration supplies trust.
    """
    _validate_github_repository(repository)
    if type(public_key) is not bytes or len(public_key) != 32:
        raise ValueError("Exact Ed25519 public signing key required")
    reference = "Owner-approved public GAM software release distribution"
    result = {}
    for edition in ("standard", "portable"):
        feed = f"/{repository}/release-channel/latest-{edition}.json"
        notes = f"/{repository}/releases"
        assets = notes + "/download/"
        result[edition] = ReleaseChannel(
            "https://raw.githubusercontent.com" + feed, "https://github.com" + notes,
            public_key, (AccessRule("raw.githubusercontent.com", feed, reference),
                         AccessRule("github.com", notes, reference),
                         AccessRule("github.com", assets, reference)),
            github_release_redirects=True, github_repository=repository, github_edition=edition)
    return result


# The release owner sets this in a reviewed source commit before the first
# trusted build: ("owner/repository", "<64 lowercase public key hex digits>").
# Never load the trust root from application data, network, or environment.
_BUNDLED_GITHUB_TRUST = ("Flameshot0209/GameArchiveManager", "0b8ea3912d60d527cb3679ebb32e070f2ad9be36427cca87b68ea50d1041d7e7")
BUNDLED_CHANNELS = ({} if _BUNDLED_GITHUB_TRUST is None else
                    github_release_channels(_BUNDLED_GITHUB_TRUST[0],
                                            bytes.fromhex(_BUNDLED_GITHUB_TRUST[1])))
