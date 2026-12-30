"""Local optional source configuration; no required account or remote service.

A profile can name only explicitly permitted source scopes and exact release
identities. Providers lacking verified automated access remain disabled.
"""
from __future__ import annotations

from pathlib import Path, PurePosixPath
import json
import os
from uuid import uuid4
from hashlib import sha256

from .acquisition_session import AuthorizedRelease
from .artwork_providers import ArtworkResolver, CoverCandidate, LibretroProvider, GameTDBProvider, OnlineGameTDBProvider, LaunchBoxProvider
from .authorized_transport import AccessRule, AuthorizedHTTPS, require_archive_source
from .pipeline_archive import _check_path

_PROFILE = "acquisition-profile.json"


def _read_json(path, maximum):
    _check_path(path, file=True)
    if path.stat().st_size > maximum:
        raise ValueError("Configuration exceeds permitted size")
    return json.loads(path.read_text(encoding="utf-8"))


def _relative(base, value):
    if not isinstance(value, str) or "\\" in value or ":" in value:
        raise ValueError("Use a safe relative path with forward slashes")
    parts = PurePosixPath(value).parts
    if not parts or PurePosixPath(value).is_absolute() or any(item in (".", "..") for item in parts):
        raise ValueError("Invalid relative configuration path")
    return _check_path(base.joinpath(*parts))


def _rules(values):
    if type(values) is not list:
        raise ValueError("Access scopes must be supplied as a list")
    result = []
    for value in values:
        if (type(value) is not dict or set(value) != {"host", "path_prefix", "permission_reference"}
                or not all(isinstance(v, str) and v.strip() for v in value.values())):
            raise ValueError("Explicit source host, path and permission reference required")
        result.append(AccessRule(**value))
    return result


def offline_profile():
    return dict(destination=None, releases=(), access_rules=(),
                artwork_resolver=ArtworkResolver((), AuthorizedHTTPS(()).fetch),
                may_use_artwork=lambda candidate: False,
                max_download_bytes=1, max_extracted_bytes=1)


def read_application_profile(layout):
    """Return profile arguments; default artwork routes are independent of acquisition."""
    profile = layout.root / _PROFILE
    if not profile.exists() and not profile.is_symlink():
        return {**offline_profile(), **_artwork_profile(layout, default_artwork_settings())}
    return parse_application_profile(layout, _read_json(profile, 8 * 1024 * 1024))


def _storage_folder(layout, value):
    if type(value) is not dict or len(value) != 1:
        raise ValueError("One explicitly selected storage folder required")
    if "relative" in value and layout.mode == "portable":
        return _relative(layout.root.parent, value["relative"])
    if "absolute" in value and isinstance(value["absolute"], str):
        path = Path(value["absolute"])
        if path.is_absolute():
            return _check_path(path)
    if "volume" in value and os.name == "nt":
        from .storage_location import resolve_windows_folder
        return resolve_windows_folder(value["volume"])
    raise ValueError("Invalid storage folder configuration")


def parse_application_profile(layout, data):
    """Validate configuration without starting workers or contacting providers."""
    if (type(data) is not dict or set(data) not in (
            {"format", "destination", "release_rules", "releases", "artwork", "limits"},
            {"format", "destination", "release_rules", "releases", "artwork", "limits", "staging"})
            or data["format"] != 1):
        raise ValueError("Unsupported application source profile")
    dest = _storage_folder(layout, data["destination"])
    if not dest.is_dir() or dest == layout.root or layout.root in dest.parents:
        raise ValueError("Select an existing archive destination outside application state")
    staging = None
    if "staging" in data:
        staging = _storage_folder(layout, data["staging"])
        if (not staging.is_dir() or any(staging == p or staging in p.parents or p in staging.parents
                                       for p in (layout.root, dest))):
            raise ValueError("Select a separate staging folder outside application state and archive destination")
    rules = _rules(data["release_rules"])
    if type(data["releases"]) is not list:
        raise ValueError("Exact release manifest entries are required")
    if not all(type(item) is dict for item in data["releases"]):
        raise ValueError("Invalid release manifest entry")
    releases = tuple(AuthorizedRelease(**{"version_id": "", **item}) for item in data["releases"])
    for entry in releases:
        require_archive_source(entry.url, rules)
    exact_ids = [entry.version_id for entry in releases if entry.version_id]
    exact_titles = [(entry.title, entry.platform, entry.edition) for entry in releases if not entry.version_id]
    if len(exact_ids) != len(set(exact_ids)) or len(exact_titles) != len(set(exact_titles)):
        raise ValueError("Duplicate release catalog entries")
    from .package_acquisition import validate_release_groups
    validate_release_groups(releases)
    artwork_args = _artwork_profile(layout, data["artwork"])
    limits = data["limits"]
    if (type(limits) is not dict or set(limits) != {"download_bytes", "extracted_bytes"}
            or any(type(value) is not int or value <= 0 or value > 2**50 for value in limits.values())):
        raise ValueError("Explicit permitted acquisition size bounds required")
    if any(entry.expected_extracted_bytes is not None and entry.expected_extracted_bytes > limits["extracted_bytes"]
           for entry in releases):
        raise ValueError("Expected extracted size exceeds authorized output limit")
    if any(entry.expected_download_bytes is not None and entry.expected_download_bytes > limits["download_bytes"]
           for entry in releases):
        raise ValueError("Expected download size exceeds authorized download limit")
    return dict(destination=dest, releases=releases, access_rules=rules, staging=staging,
                **artwork_args, max_download_bytes=limits["download_bytes"],
                max_extracted_bytes=limits["extracted_bytes"])


def _artwork_profile(layout, artwork):
    if (type(artwork) is not dict or set(artwork) !=
            {"enabled", "rules", "gametdb_index", "launchbox_index", "launchbox_access_verified"}):
        raise ValueError("Invalid artwork provider profile")
    enabled = artwork["enabled"]
    if (type(enabled) is not list or not all(item in ("Libretro", "GameTDB", "LaunchBox")
            for item in enabled) or len(enabled) != len(set(enabled))):
        raise ValueError("Unsupported artwork provider order")
    art_rules = _rules(artwork["rules"])
    from .artwork_transport import ArtworkTransport
    transport = ArtworkTransport(AuthorizedHTTPS(art_rules, timeout=15))
    providers = []
    for name in enabled:
        if name == "Libretro":
            providers.append(LibretroProvider(transport.fetch))
        elif name == "GameTDB":
            if artwork["gametdb_index"] is None:
                providers.append(OnlineGameTDBProvider(transport.fetch))
            else:
                index = _relative(layout.artwork_directory(), artwork["gametdb_index"])
                _check_path(index, file=True)
                if index.stat().st_size > 32 * 1024 * 1024:
                    raise ValueError("GameTDB index exceeds size bound")
                providers.append(GameTDBProvider.from_database_zip(index.read_bytes()))
        elif name == "LaunchBox" and artwork["launchbox_access_verified"] is True:
            index = _relative(layout.artwork_directory(), artwork["launchbox_index"])
            entries = _read_json(index, 32 * 1024 * 1024)
            providers.append(LaunchBoxProvider(
                [CoverCandidate(**entry) for entry in entries], automated_access_verified=True))
    # Artwork only: choose a unique English-market cover where region was not specified.
    # Explicit release region/source identity always wins. Distinct titles remain review-only.
    return dict(artwork_resolver=ArtworkResolver(providers, transport.fetch,
                    preferred_regions=("USA","World","Europe"),catalog_spelling=True),
                may_use_artwork=lambda item: item.provider in enabled and any(
                    rule.permits(item.url) for rule in art_rules),
                auto_artwork=bool(providers))

def default_artwork_settings():
    """Previously verified public distribution routes; explicit profiles can disable them."""
    from .artwork_providers import LIBRETRO_SYSTEMS
    rules = []
    for system in LIBRETRO_SYSTEMS.values():
        repo = system.replace(" ", "_")
        rules.extend((
            dict(host="thumbnails.libretro.com", path_prefix=f"/{system}/Named_Boxarts/",
                 permission_reference="https://docs.libretro.com/guides/import-content/"),
            dict(host="api.github.com", path_prefix=f"/repos/libretro-thumbnails/{repo}/git/trees/",
                 permission_reference="https://docs.github.com/en/rest/git/trees"),
            dict(host="raw.githubusercontent.com", path_prefix=f"/libretro-thumbnails/{repo}/master/Named_Boxarts/",
                 permission_reference="https://github.com/libretro-thumbnails/libretro-thumbnails"),
        ))
    rules.extend((
        dict(host="www.gametdb.com", path_prefix="/wiitdb.zip",
             permission_reference="https://www.gametdb.com/Wii/Downloads"),
        dict(host="art.gametdb.com", path_prefix="/wii/cover/",
             permission_reference="https://www.gametdb.com/Main/FAQ"),
    ))
    return dict(enabled=["Libretro", "GameTDB"], rules=rules, gametdb_index=None,
                launchbox_index=None, launchbox_access_verified=False)


def profile_document(layout):
    path = layout.root / _PROFILE
    if not path.exists() and not path.is_symlink():
        return None, None
    data = _read_json(path, 8 * 1024 * 1024)
    return data, sha256(path.read_bytes()).hexdigest()


def configured_destination(layout, directory):
    path = _check_path(Path(directory))
    if not path.is_dir() or path == layout.root or layout.root in path.parents:
        raise ValueError("Select an existing archive folder outside application state")
    if layout.mode == "portable":
        try:
            relative = path.relative_to(layout.root.parent)
            if relative.parts:
                return {"relative": relative.as_posix()}
        except ValueError:
            pass
    if os.name == "nt":
        from .storage_location import capture_windows_folder
        return capture_windows_folder(path)
    return {"absolute": str(path)}


def save_application_profile(layout, data, expected_digest):
    """Publish only a validated local config, without starting any network work."""
    from ..core.application_layout import ApplicationLayout
    if ApplicationLayout._open(layout.root, layout.mode, create=False) != layout:
        raise ValueError("Application layout identity changed")
    parse_application_profile(layout, data)
    path = layout.root / _PROFILE
    _old, current_digest = profile_document(layout)
    if current_digest != expected_digest:
        raise ValueError("Source configuration changed; reopen settings")
    serialized = json.dumps(data, indent=2, ensure_ascii=True).encode("utf-8")
    if len(serialized) > 8*1024*1024:
        raise ValueError("Configuration exceeds permitted size")
    stage = layout.root / f".profile-{uuid4().hex}.pending"
    with stage.open("xb") as stream:
        stream.write(serialized)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        _old, digest = profile_document(layout)
        if digest != expected_digest:
            raise ValueError("Source configuration changed before saving")
        if digest is None:
            # Windows rename is non-overwriting, unlike Unix rename. On other
            # platforms an exclusive hardlink provides the same refusal.
            if os.name == "nt":
                stage.rename(path)
            else:
                os.link(stage, path)
        else:
            os.replace(stage, path)
    finally:
        if stage.exists():
            stage.unlink()
    return True
