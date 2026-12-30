"""Offline, explicitly confirmed release preparation; never publishes or creates keys.

Run from the development environment with PYTHONPATH=src. The owner supplies
an independently controlled Ed25519 PEM private key outside the package and
output directories. Only the public envelope and sealed application ZIP are
written; no account credentials, user library or games are included.
"""
from __future__ import annotations

import argparse
import base64
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
import re
from urllib.parse import urlsplit
import zipfile

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from game_archive_manager.core.portable_bootstrap import canonical, check_path, runtime_version, verify_payload
from game_archive_manager.core.package_maintenance import _digest
from game_archive_manager.core.standard_installation import _inventory
from game_archive_manager.core.release_channel import BUNDLED_CHANNELS, ReleaseChannel
from game_archive_manager.library.authorized_transport import AccessRule


def prepare_release(source, destination, manifest_sha, *, edition, current, asset_url,
                    expires, channel, private_key, confirmed=False):
    if confirmed is not True:
        raise PermissionError("Explicit local release preparation confirmation required")
    if not isinstance(private_key, Ed25519PrivateKey) or private_key.public_key().public_bytes_raw() != channel.public_key:
        raise ValueError("Signing key does not match the independently selected release channel")
    if not channel.permits_asset(asset_url):
        raise ValueError("Release asset URL is outside the approved channel")
    name = urlsplit(asset_url).path.rsplit("/", 1)[-1]
    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]*\.zip", name):
        raise ValueError("Choose an ordinary ZIP asset name")
    source = check_path(source)
    target = Path(destination)
    if not target.is_absolute() or target.exists() or target.is_symlink():
        raise ValueError("Choose a new absolute release output directory")
    check_path(target.parent)
    if target == source or source in target.parents or target in source.parents:
        raise ValueError("Release output must be separate from the qualified package")
    version = runtime_version(source / "app/site")
    verify_payload(source, manifest_sha, expected_edition=edition, expected_version=version)
    if edition not in ("standard", "portable"):
        raise ValueError("Unknown release edition")
    # Validate version, expiry and URL before allocating a large archive.
    doc = {"format": 1, "application": "Game Archive Manager", "version": version,
           "edition": edition, "url": asset_url, "size": 1, "sha256": "0"*64,
           "runtime_manifest_sha256": manifest_sha, "expires": expires}
    def envelope(fields):
        raw = canonical(fields)
        return canonical({"manifest": base64.b64encode(raw).decode("ascii"),
                          "signature": base64.b64encode(private_key.sign(raw)).decode("ascii")})
    channel.verify(envelope(doc), current=current, edition=edition)
    files, directories = _inventory(source)
    if not {"GAM.exe", "Launch-GAM.py", "portable-manifest.json"} <= set(files):
        raise ValueError("Qualified native launcher package required")
    if edition == "standard" and "Launch-GAM.cmd" in files:
        raise ValueError("Standard package contains a Portable launcher")
    target.mkdir()
    archive = target / name
    with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=1) as output:
        for folder in sorted(directories):
            output.write(check_path(source / folder), folder)
        for file in sorted(files):
            output.write(check_path(source / file, file=True), file)
    # Verify the actual archive bytes against the original inventory. Never
    # sign an incomplete, mixed or newly changed application package.
    with zipfile.ZipFile(archive) as stored:
        file_entries = {item.filename: item for item in stored.infolist() if not item.is_dir()}
        dir_entries = {item.filename.rstrip("/") for item in stored.infolist() if item.is_dir()}
        if set(file_entries) != set(files) or dir_entries != directories:
            raise ValueError("Prepared release archive differs from qualified inventory")
        for file, entry in file_entries.items():
            digest = sha256()
            with stored.open(entry) as stream:
                for block in iter(lambda: stream.read(1024*1024), b""):
                    digest.update(block)
            if digest.hexdigest() != files[file]:
                raise ValueError("Prepared release file changed")
    if _inventory(source) != (files, directories):
        raise ValueError("Qualified application package changed during release preparation")
    doc.update(size=archive.stat().st_size, sha256=_digest(archive))
    signed = envelope(doc)
    verified = channel.verify(signed, current=current, edition=edition)
    feed = target / f"latest-{edition}.json"
    with feed.open("xb") as stream:
        stream.write(signed)
    return archive, feed, verified


def prepare_portable_companion(portable_archive, release, standard_source, standard_manifest,
                               *, channel, private_key, confirmed=False):
    """Build the exact same-version Standard setup and sign both companion assets."""
    from game_archive_manager.core.portable_companion import companion_urls, verify_companion
    from game_archive_manager.core.windows_setup import build_windows_setup
    from game_archive_manager.core.signed_updates import verify_release
    if confirmed is not True:
        raise PermissionError("Explicit companion preparation required")
    if not isinstance(private_key, Ed25519PrivateKey) or private_key.public_key().public_bytes_raw() != channel.public_key:
        raise ValueError("Signing key does not match selected public trust")
    portable_archive = check_path(portable_archive, file=True)
    standard_source = check_path(standard_source)
    version = release.version
    # This function is reachable only from the offline release tool. Revalidate
    # the existing signature as a strictly newer update against 0.0.0.
    if verify_release(release.signed_bytes, release.signature, public_key=channel.public_key,
                      current="0.0.0", edition="portable", permits=channel.permits_asset) != release:
        raise ValueError("Prepared Portable release evidence changed")
    feed_url, portable_url, setup_url = companion_urls(channel, version)
    if release.edition != "portable" or release.url != portable_url:
        raise ValueError("Companion requires exact Portable release")
    # The earlier release preparation verified the signed ZIP and its source.
    if portable_archive.stat().st_size != release.size or _digest(portable_archive) != release.sha256:
        raise ValueError("Prepared Portable ZIP changed")
    verify_payload(standard_source, standard_manifest, expected_edition="standard", expected_version=version)
    setup = portable_archive.parent / setup_url.rsplit("/", 1)[-1]
    feed = portable_archive.parent / feed_url.rsplit("/", 1)[-1]
    if feed.exists() or feed.is_symlink():
        raise FileExistsError("Companion descriptor already exists")
    build_windows_setup(standard_source, setup, standard_manifest, confirmed=True)
    doc = {"format":1, "purpose":"portable-creation", "application":"Game Archive Manager",
           "version":version, "portable":{"url":portable_url, "size":release.size, "sha256":release.sha256,
                                          "runtime_manifest_sha256":release.runtime_manifest_sha256},
           "setup":{"url":setup_url, "size":setup.stat().st_size,"sha256":_digest(setup)},
           "expires":release.expires.strftime("%Y-%m-%dT%H:%M:%SZ")}
    raw = canonical(doc)
    signed = canonical({"manifest":base64.b64encode(raw).decode("ascii"),
                        "signature":base64.b64encode(private_key.sign(raw)).decode("ascii")})
    verified = verify_companion(signed, channel, current=version)
    with feed.open("xb") as output:
        output.write(signed)
    return setup, feed, verified


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source", "destination", "key"):
        parser.add_argument("--"+name, type=Path, required=True)
    for name in ("manifest-sha", "current", "expires"):
        parser.add_argument("--"+name, required=True)
    for name in ("asset-url", "manifest-url", "notes-url"):
        parser.add_argument("--"+name)
    parser.add_argument("--github-channel", action="store_true",
                        help="Use only the reviewed bundled GitHub release trust")
    parser.add_argument("--edition", choices=("standard", "portable"), required=True)
    parser.add_argument("--standard-source", type=Path,
                        help="Build a same-version authenticated Standard setup companion for Portable creation")
    parser.add_argument("--standard-manifest-sha")
    parser.add_argument("--encrypted-key", action="store_true")
    parser.add_argument("--confirmed", action="store_true")
    args = parser.parse_args(argv)
    if not args.confirmed:
        parser.error("Explicit --confirmed required for local release preparation")
    if bool(args.standard_source) != bool(args.standard_manifest_sha) or (args.standard_source is not None
            and (not args.github_channel or args.edition != "portable")):
        parser.error("Companion requires a qualified Standard source and manifest, plus the Portable GitHub release")
    if args.github_channel:
        if any((args.asset_url, args.manifest_url, args.notes_url)):
            parser.error("Bundled GitHub channel cannot be overridden")
        channel = BUNDLED_CHANNELS.get(args.edition)
        if channel is None or channel.github_repository is None:
            parser.error("Owner-approved GitHub public trust has not been provisioned")
    elif not all((args.asset_url, args.manifest_url, args.notes_url)):
        parser.error("Explicit release URLs or --github-channel required")
    key_path = check_path(args.key, file=True)
    source = check_path(args.source)
    destination = args.destination.absolute()
    if (key_path == source or source in key_path.parents or key_path == destination
            or destination in key_path.parents or key_path.stat().st_size > 65536):
        parser.error("Keep the private signing key outside all package/output trees")
    if args.standard_source is not None:
        standard = check_path(args.standard_source)
        if key_path == standard or standard in key_path.parents:
            parser.error("Keep private signing key outside Standard source")
    password = None
    if args.encrypted_key:
        from getpass import getpass
        password = getpass("Private signing key passphrase: ").encode("utf-8")
    key = load_pem_private_key(key_path.read_bytes(), password=password)
    if not isinstance(key, Ed25519PrivateKey):
        parser.error("Ed25519 private key required")
    def rule(url):
        parts = urlsplit(url)
        return AccessRule(parts.netloc, parts.path, "Explicit owner-approved public release distribution")
    if args.github_channel:
        asset_url = channel.github_asset_url(runtime_version(source / "app/site"))
    else:
        channel = ReleaseChannel(args.manifest_url, args.notes_url, key.public_key().public_bytes_raw(),
                                 tuple(rule(url) for url in (args.manifest_url, args.notes_url, args.asset_url)))
        asset_url = args.asset_url
    asset, feed, verified = prepare_release(
        source, destination, args.manifest_sha, edition=args.edition, current=args.current,
        asset_url=asset_url, expires=args.expires, channel=channel, private_key=key, confirmed=True)
    print(f"Prepared locally: {asset.name}, {feed.name} ({verified.version}, {verified.edition})")
    if args.standard_source is not None:
        setup, descriptor, _ = prepare_portable_companion(asset, verified, args.standard_source,
            args.standard_manifest_sha, channel=channel, private_key=key, confirmed=True)
        print(f"Prepared locally: {setup.name}, {descriptor.name}")
    print("Public signing key:", channel.public_key.hex())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
