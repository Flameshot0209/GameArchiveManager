"""Explicit, volume-qualified storage folders; never adopt a reused drive letter."""
from pathlib import Path
from .drive_identity import ArchiveLocation, normalize_drive_root, normalize_volume_id
from .pipeline_archive import _check_path


def _api(api):
    if api is None:
        from .windows_volume_provider import _Win32VolumeApi
        return _Win32VolumeApi()
    return api


def capture_windows_folder(path, *, api=None):
    path = _check_path(path)
    if not path.is_dir() or not path.relative_to(path.anchor).parts:
        raise ValueError("Select an existing folder, not a whole drive")
    adapter = _api(api)
    root = normalize_drive_root(path.anchor)
    location = ArchiveLocation(adapter.root_volume_name(root), str(path.relative_to(path.anchor)))
    if normalize_volume_id(adapter.root_volume_name(root)) != location.volume_id:
        raise ValueError("Storage volume changed while selecting folder")
    return {"volume": {"id": location.volume_id, "path": location.relative_path}}


def resolve_windows_folder(value, *, api=None):
    if type(value) is not dict or set(value) != {"id", "path"}:
        raise ValueError("Invalid volume-qualified storage folder")
    location = ArchiveLocation(value["id"], value["path"])
    adapter = _api(api)
    name = "\\\\?\\Volume{" + location.volume_id + "}\\"
    try:
        mounts = adapter.mount_paths(name)
    except OSError as exc:
        raise ValueError("Selected storage volume unavailable; reconnect it and restart") from exc
    if type(mounts) is not tuple:
        raise ValueError("Invalid storage mount evidence")
    roots = []
    for mount in mounts:
        try:
            root = normalize_drive_root(mount)
        except ValueError:
            # Folder mount paths do not provide an ordinary drive-letter root.
            continue
        roots.append(root)
    if len(roots) != 1:
        raise ValueError("Selected storage volume has no unique drive letter; reconnect it and restart")
    root = roots[0]
    if normalize_volume_id(adapter.root_volume_name(root)) != location.volume_id:
        raise ValueError("Selected drive letter belongs to another volume")
    path = _check_path(Path(root + location.relative_path))
    if not path.is_dir():
        raise ValueError("Selected storage folder is missing; reconnect it and restart")
    if normalize_volume_id(adapter.root_volume_name(root)) != location.volume_id:
        raise ValueError("Selected storage volume changed during resolution")
    return path


def describe_location(value, default):
    if not isinstance(value, dict) or not value:
        return default
    if "volume" in value and isinstance(value["volume"], dict):
        return f'{value["volume"].get("path", "?")} (volume {value["volume"].get("id", "?")})'
    return str(next(iter(value.values())))
