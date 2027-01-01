"""Purpose-specific authenticated Portable creation, not an update channel."""
from __future__ import annotations

import base64
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
from urllib.error import HTTPError
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .portable_bootstrap import canonical, check_path, verify_payload
from .signed_updates import _MAX_ASSET, _HEX, _version, _unpack_authenticated_payload
from .release_channel import ReleaseChannel
from ..library.authorized_transport import AccessRule, AuthorizedHTTPS


@dataclass(frozen=True)
class PackageAsset:
    url: str
    size: int
    sha256: str
    runtime_manifest_sha256: str
    edition: str
    version: str


@dataclass(frozen=True)
class Companion:
    portable: PackageAsset
    setup_url: str
    setup_size: int
    setup_sha256: str
    expires: datetime
    envelope: bytes


def companion_urls(channel, version):
    if not isinstance(channel, ReleaseChannel) or channel.github_repository is None:
        raise ValueError("Owner-approved public GitHub release trust required")
    _version(version)
    repository = channel.github_repository
    feed = f"https://raw.githubusercontent.com/{repository}/release-channel/companion-{version}.json"
    base = f"https://github.com/{repository}/releases/download/v{version}"
    return feed, f"{base}/GAM-portable-{version}.zip", f"{base}/GAM-setup-{version}.exe"


def _exact_rules(urls):
    return tuple(AccessRule(urlsplit(url).netloc, urlsplit(url).path,
                            "Owner-approved GAM companion distribution") for url in urls)


def verify_companion(envelope, channel, *, current, now=None):
    """Authenticate both artifacts at the exact installed version, never a downgrade."""
    feed, zip_url, setup_url = companion_urls(channel, current)
    if type(envelope) is not bytes or not 0 < len(envelope) <= 32768:
        raise ValueError("Invalid companion envelope length")
    obj = json.loads(envelope.decode("ascii"))
    if type(obj) is not dict or set(obj) != {"manifest", "signature"}:
        raise ValueError("Invalid companion envelope")
    raw, sig = (base64.b64decode(obj[key], validate=True) for key in ("manifest", "signature"))
    if not 0 < len(raw) <= 16384 or len(sig) != 64:
        raise ValueError("Invalid companion signature bounds")
    try:
        Ed25519PublicKey.from_public_bytes(channel.public_key).verify(sig, raw)
    except InvalidSignature as exc:
        raise ValueError("Companion signature is invalid") from exc
    doc = json.loads(raw.decode("ascii"))
    if (type(doc) is not dict or set(doc) != {"format", "purpose", "application", "version", "portable", "setup", "expires"}
            or canonical(doc) != raw or type(doc["format"]) is not int or doc["format"] != 1
            or doc["purpose"] != "portable-creation" or doc["application"] != "Game Archive Manager"
            or doc["version"] != current):
        raise ValueError("Companion does not match this installed GAM version")
    portable, setup = doc["portable"], doc["setup"]
    if (type(portable) is not dict or set(portable) != {"url", "size", "sha256", "runtime_manifest_sha256"}
            or type(setup) is not dict or set(setup) != {"url", "size", "sha256"}
            or portable["url"] != zip_url or setup["url"] != setup_url):
        raise ValueError("Companion assets do not match the approved repository and version")
    for asset in (portable, setup):
        if (type(asset["size"]) is not int or not 0 < asset["size"] <= _MAX_ASSET
                or not isinstance(asset["sha256"], str) or not _HEX.fullmatch(asset["sha256"])):
            raise ValueError("Invalid companion asset size or digest")
    if not isinstance(portable["runtime_manifest_sha256"], str) or not _HEX.fullmatch(portable["runtime_manifest_sha256"]):
        raise ValueError("Invalid companion runtime digest")
    expires = datetime.strptime(doc["expires"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc) if now is None else now
    if now.tzinfo is None or expires <= now:
        raise ValueError("Companion descriptor expired")
    return Companion(PackageAsset(**portable, edition="portable", version=current),
                     setup_url, setup["size"], setup["sha256"], expires, envelope)


def fetch_companion(channel, *, current, opener=None):
    def exact(version):
        feed, _, _ = companion_urls(channel, version)
        with AuthorizedHTTPS(_exact_rules((feed,)), opener=opener).open(feed, max_bytes=32768) as stream:
            raw = stream.read(32769)
        return verify_companion(raw, channel, current=version)

    try:
        return exact(current)
    except HTTPError as exc:
        # A bootstrap or retired version may have no public companion. Only
        # a genuine missing descriptor permits fallback; invalid signatures,
        # redirects and other transport failures must not be bypassed.
        if exc.code != 404:
            exc.close()
            raise
        exc.close()
    with AuthorizedHTTPS(_exact_rules((channel.manifest_url,)), opener=opener).open(
            channel.manifest_url, max_bytes=32768) as stream:
        latest = channel.verify(stream.read(32769), current=current, edition="portable")
    companion = exact(latest.version)
    if (companion.portable.url != latest.url or companion.portable.size != latest.size
            or companion.portable.sha256 != latest.sha256
            or companion.portable.runtime_manifest_sha256 != latest.runtime_manifest_sha256):
        raise ValueError("Newer companion does not match the authenticated release")
    return companion


def _download(path, url, size, expected_hash, open_asset):
    digest, count = sha256(), 0
    with open_asset(url, max_bytes=size) as source, path.open("xb") as output:
        while block := source.read(min(1024*1024, size-count+1)):
            if type(block) is not bytes:
                raise ValueError("Invalid companion response")
            count += len(block)
            if count > size:
                raise ValueError("Companion asset exceeds signed size")
            digest.update(block)
            output.write(block)
        output.flush()
        os.fsync(output.fileno())
    if count != size or digest.hexdigest() != expected_hash:
        raise ValueError("Companion asset does not match signed bytes")
    _validate_file(path, size, expected_hash)


def _validate_file(path, size, digest):
    path = check_path(path, file=True)
    h = sha256()
    with path.open("rb") as source:
        before = os.fstat(source.fileno())
        if before.st_size != size:
            raise ValueError("Companion asset size changed")
        for block in iter(lambda: source.read(1024*1024), b""):
            h.update(block)
        after = os.fstat(source.fileno())
    if ((before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
            != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) or h.hexdigest() != digest):
        raise ValueError("Companion asset bytes changed")


def create_portable(target, companion, channel, *, current, source=None, confirmed=False, opener=None):
    """Create an authenticated fresh or closed-source clone; never overwrite.

    Failed staging is retained outside the requested Portable directory.
    The exact setup executable is supplied by the same signed descriptor.
    """
    if confirmed is not True:
        raise PermissionError("Explicit Portable creation required")
    if type(companion) is not Companion:
        raise ValueError("Authenticated companion required")
    version = companion.portable.version
    if _version(version) < _version(current):
        raise ValueError("Portable creation cannot install an older GAM version")
    actual = verify_companion(companion.envelope, channel, current=version)
    if companion != actual:
        raise ValueError("Companion evidence changed")
    target = Path(target).absolute()
    parent = check_path(target.parent)
    if target.exists() or target.is_symlink():
        raise FileExistsError("Choose a new Portable folder")
    if source is not None:
        source = check_path(source)
        if source == target or source in target.parents or target in source.parents:
            raise ValueError("Portable output must be separate from Standard data")
    feed, package_url, setup_url = companion_urls(channel, version)
    # Exact scoped public CDN transport; regular update scope remains unchanged.
    transport = ReleaseChannel(feed, channel.notes_url, channel.public_key,
                              _exact_rules((feed, channel.notes_url, package_url, setup_url)),
                              github_release_redirects=True)
    def open_asset(url, *, max_bytes):
        return transport.open_asset(url, max_bytes=max_bytes, opener=opener)
    stage = parent / (".gam-portable-create-" + uuid4().hex)
    stage.mkdir()
    try:
        payload = stage / "portable.zip"
        package = companion.portable
        _download(payload, package.url, package.size, package.sha256, open_asset)
        candidate = _unpack_authenticated_payload(payload, package)
        from .standard_installation import _inventory
        sealed = _inventory(candidate)
        setup = candidate / "GAM Setup.exe"
        _download(setup, companion.setup_url, companion.setup_size, companion.setup_sha256, open_asset)
        if source is not None:
            from .library_clone import stage_closed_library_clone
            with stage_closed_library_clone(source, "standard", candidate, "portable", confirmed=True) as clone:
                clone.publish()
        verify_payload(candidate, package.runtime_manifest_sha256, expected_edition="portable", expected_version=version)
        _validate_file(setup, companion.setup_size, companion.setup_sha256)
        if _inventory(candidate) != sealed:
            raise ValueError("Extracted companion runtime changed")
        # Remove only the exact authenticated temporary archive before publication.
        _validate_file(payload, package.size, package.sha256)
        payload.unlink()
        if target.exists() or target.is_symlink():
            raise FileExistsError("Portable destination appeared during creation")
        candidate.rename(target)
        try:
            stage.rmdir()
        except OSError:
            pass  # Published successfully; unexpected staging evidence retained.
        return target
    except Exception as exc:
        raise RuntimeError(f"Portable creation did not finish; inspect retained staging at {stage}: {exc}") from exc
