"""Durable artwork in the explicit generated owner runtime, never production."""
import json
import os
import stat
from pathlib import Path
from ..core.runtime_run import RuntimeFixtureRun, _identity
from ..core.runtime_owned_directory import RuntimeOwnedDirectory
from .generated_import_review import _read_exact
from .persistent_artwork_cache import ArtworkStore, PersistentArtworkCache
from .persistent_drive_registry import _ordinary_path

_PREFIX = "gam-owner-artwork-store-"
_MARKER = "gam-owner-artwork-store.json"
_DEV = dict(development_mode=True, confirmed=True)


def _file_identity(path):
    _ordinary_path(path)
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_ino <= 0:
        raise ValueError("Artwork store must be an exact ordinary file.")
    return info.st_dev, info.st_ino


def _name(value, prefix):
    if type(value) is not str or Path(value).name != value or not value.startswith(prefix):
        raise ValueError("Invalid generated artwork directory name.")
    return value


def _read_marker(runtime):
    path = runtime.checked_path("logs") / _MARKER
    raw, identity, digest = _read_exact(path)
    if len(raw) > 16384:
        raise ValueError("Artwork receipt exceeds its bound.")
    return json.loads(raw), identity, digest


class _ScopedArtworkCache(PersistentArtworkCache):
    def _ensure_open(self):
        super()._ensure_open()
        guard = getattr(self, "_runtime_guard", None)
        if guard is not None:
            guard()


def open_live_artwork(placement, *, create=False):
    """Resolve only the independently recorded store under the checked runtime."""
    placement.require_library()
    runtime = placement.run.runtime
    marker = runtime.checked_path("logs") / _MARKER
    try:
        marker.lstat()
    except FileNotFoundError:
        if not create:
            return None
        with placement.admission("indexing", confirmed=True):
            owned = RuntimeOwnedDirectory.create(placement.run, _PREFIX, **_DEV)
            cache = PersistentArtworkCache.create(owned.checked_directory(), runtime.runtime_id,
                                                   development_mode=True)
            try:
                path = cache.store.path
                value = dict(version=1, run=placement.run.receipt(), runtime_id=runtime.runtime_id,
                    directory=owned.path.name, directory_identity=list(owned.identity),
                    store_directory=path.parent.name, store_directory_identity=list(_identity(path.parent)),
                    file_identity=list(_file_identity(path)), store_id=cache.store.store_id)
                raw = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf8")
                with marker.open("xb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
            finally:
                cache.close()
    value, marker_id, marker_digest = _read_marker(runtime)
    if (type(value) is not dict or set(value) != {"version", "run", "runtime_id", "directory",
            "directory_identity", "store_directory", "store_directory_identity", "file_identity", "store_id"}
            or value["version"] != 1 or value["runtime_id"] != runtime.runtime_id):
        raise ValueError("Invalid generated artwork receipt.")
    run = RuntimeFixtureRun.reopen(value["run"], development_mode=True)
    if run.runtime.root != runtime.root or run.runtime.runtime_id != runtime.runtime_id:
        raise ValueError("Artwork belongs to a different generated runtime.")
    run.require_workload_gate(placement.resource_gate)
    owned = RuntimeOwnedDirectory(run, run.directory / _name(value["directory"], _PREFIX),
                                  _PREFIX, tuple(value["directory_identity"]))
    parent = owned.checked_directory() / _name(value["store_directory"], "gam-artwork-fixture-")
    path = parent / "front_covers.sqlite3"

    def guard():
        if _read_marker(runtime)[1:] != (marker_id, marker_digest):
            raise ValueError("Original generated artwork receipt changed.")
        owned.checked_directory()
        if (list(_identity(parent)) != value["store_directory_identity"] or
                list(_file_identity(path)) != value["file_identity"]):
            raise ValueError("Original generated artwork store identity changed.")

    guard()
    cache = _ScopedArtworkCache.open(ArtworkStore(path, value["store_id"], runtime.runtime_id),
                                    runtime.runtime_id, development_mode=True)
    cache._runtime_guard = guard
    cache._ensure_open()
    return cache
