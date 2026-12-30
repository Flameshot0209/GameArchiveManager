"""Explicit generated runtime roots, with no implicit host-storage fallback.

This is a development storage-placement component, not the production
installer or a filesystem security sandbox. A checked path is a snapshot,
not an open filesystem lease. Modules must retain their own admission,
file-identity and recovery checks when they subsequently use a path.
"""
from dataclasses import dataclass
import json
from pathlib import Path
import os
import stat
import sys
from tempfile import mkdtemp
from uuid import UUID, uuid4

from .setup_assessment import MODES, PROFILES, _SetupWinApi
from ..library.drive_identity import normalize_drive_root, normalize_relative_path
from ..library.persistent_drive_registry import _ordinary_path

# All app-owned roles are relative to the explicitly selected runtime
# directory. `work` is itself a guarded parent of two staging roles.
_ROLES = (
    ("app", "app"),
    ("data", "data"),
    ("work", "work"),
    ("downloads", "work/downloads"),
    ("extraction", "work/extraction"),
    ("archives", "archives"),
    ("logs", "logs"),
    ("cache", "cache"),
    ("temp", "temp"),
)
_MARKER = ".gam-runtime.json"
_MAX_MARKER = 8192
_SCHEMA = 1


@dataclass(frozen=True)
class RuntimeConfig:
    mode: str
    profile: str

    def __post_init__(self):
        if type(self.mode) is not str or self.mode not in MODES:
            raise ValueError("Explicit Standard or Portable mode required.")
        if type(self.profile) is not str or self.profile not in PROFILES:
            raise ValueError("Explicit resource profile required.")


def _dev(value):
    if value is not True:
        raise PermissionError("Explicit generated-runtime development opt-in required.")


def _uuid(value):
    if type(value) is not str or str(UUID(value)) != value or UUID(value).int == 0:
        raise ValueError("Exact non-nil canonical runtime ID required.")
    return value


def _directory(path):
    """Return an existing ordinary directory's identity, never a resolved link."""
    _ordinary_path(path)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_ino <= 0:
        raise ValueError("Ordinary directory with a usable identity required.")
    return info


def _volume(path, *, writable=False):
    """Windows GUID, not drive letter. POSIX device identity for local tests."""
    if sys.platform == "win32":
        root = normalize_drive_root(path.anchor)
        api = _SetupWinApi()
        with api.quiet_errors():
            before = api.root_volume_id(root)
            kind = api._kind(root)
            if kind not in (2, 3):
                raise ValueError("Runtime requires an observed local fixed/removable volume.")
            if writable:
                observed = api.storage(root)
                if (not observed.identity_rechecked or observed.read_only is not False
                        or not observed.caller_available):
                    raise ValueError("Runtime creation requires writable local storage with free space.")
            if before != api.root_volume_id(root) or kind != api._kind(root):
                raise ValueError("Runtime volume identity changed during observation.")
        return "windows:" + before
    # Generated tests on other systems are not installation qualification.
    return "dev-posix:" + str(_directory(path).st_dev)


def _file_signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _read_marker(path):
    _ordinary_path(path)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_ino <= 0
            or info.st_nlink != 1 or not 0 < info.st_size <= _MAX_MARKER):
        raise ValueError("Invalid or substituted runtime marker file.")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if _file_signature(opened) != _file_signature(info):
            raise ValueError("Runtime marker changed before reading.")
        raw = stream.read(_MAX_MARKER + 1)
        if _file_signature(os.fstat(stream.fileno())) != _file_signature(opened):
            raise ValueError("Runtime marker changed during reading.")
    _ordinary_path(path)
    if (len(raw) != info.st_size
            or _file_signature(path.lstat()) != _file_signature(info)):
        raise ValueError("Runtime marker changed after reading.")
    return raw, (info.st_dev, info.st_ino)


def _encode(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode("ascii")


def _decode(raw):
    def strict(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate runtime marker key.")
            result[key] = value
        return result

    try:
        value = json.loads(raw.decode("ascii"), object_pairs_hook=strict)
    except (ValueError, UnicodeError, RecursionError) as exc:
        raise ValueError("Invalid runtime marker encoding.") from exc
    if (type(value) is not dict
            or set(value) != {"schema", "runtime_id", "mode", "profile", "volume", "root_inode", "directories"}
            or type(value["schema"]) is not int or value["schema"] != _SCHEMA):
        raise ValueError("Unsupported runtime marker schema.")
    _uuid(value["runtime_id"])
    RuntimeConfig(value["mode"], value["profile"])
    volume = value["volume"]
    if type(volume) is not str:
        raise ValueError("Invalid runtime volume identity.")
    if volume.startswith("windows:"):
        _uuid(volume[len("windows:"):])
    elif not (volume.startswith("dev-posix:") and volume[len("dev-posix:"):].isascii()
              and volume[len("dev-posix:"):].isdigit()):
        raise ValueError("Invalid runtime volume identity.")
    dirs = value["directories"]
    if type(dirs) is not dict or set(dirs) != {relative for _, relative in _ROLES}:
        raise ValueError("Unexpected runtime layout.")
    ids = [value["root_inode"], *dirs.values()]
    if any(type(number) is not int or number <= 0 for number in ids) or len(set(ids)) != len(ids):
        raise ValueError("Invalid or duplicate runtime directory identity.")
    if _encode(value) != raw:
        raise ValueError("Noncanonical runtime marker.")
    return value


def _directory_evidence(root, expected_volume=None):
    info = _directory(root)
    volume = _volume(root)
    if expected_volume is not None and volume != expected_volume:
        raise ValueError("Runtime selected volume no longer matches.")
    ids = {}
    for _, relative in _ROLES:
        child = _directory(root / relative)
        if child.st_dev != info.st_dev:
            raise ValueError("Runtime directory crosses a volume boundary.")
        ids[relative] = child.st_ino
    after = _directory(root)
    if (after.st_dev, after.st_ino) != (info.st_dev, info.st_ino) or _volume(root) != volume:
        raise ValueError("Runtime root changed during observation.")
    return volume, info.st_ino, ids


class RuntimeRoot:
    """Created only for a new generated fixture root; reopen with exact receipt.

    Reopening at an explicitly selected new path can recognize the same
    ordinary directories on the same observed volume. Cross-host identifier
    changes, copied layouts, missing roots and substitutions require review;
    no migration, automatic rebind or host-path fallback is implemented.
    """
    def __init__(self):
        raise TypeError("Use explicit RuntimeRoot.create or open.")

    @classmethod
    def create(cls, target, config, *, development_mode=False, confirmed=False):
        _dev(development_mode)
        if confirmed is not True:
            raise PermissionError("Explicit creation of a new generated runtime root required.")
        if type(config) is not RuntimeConfig:
            raise ValueError("Exact runtime configuration required.")
        root = Path(target)
        # Only a dedicated new child of an explicitly selected directory.
        if not root.is_absolute() or not root.name or len(root.name) > 180:
            raise ValueError("Explicit new absolute runtime directory required.")
        if normalize_relative_path(root.name) != root.name or "\\" in root.name:
            raise ValueError("Unsafe runtime directory name.")
        parent = root.parent
        before = _directory(parent)
        volume = _volume(parent, writable=True)
        # Exclusive mkdir: no adoption, overwrite, or reuse of existing paths.
        root.mkdir()
        created = _directory(root)
        created_roles = {}
        for _, relative in _ROLES:
            after = _directory(parent)
            current = _directory(root)
            if ((before.st_dev, before.st_ino) != (after.st_dev, after.st_ino)
                    or (created.st_dev, created.st_ino) != (current.st_dev, current.st_ino)
                    or current.st_dev != before.st_dev or _volume(root) != volume):
                raise ValueError("Runtime parent or root identity changed during creation.")
            child = root / relative
            if child.parent != root:
                parent_relative = child.parent.relative_to(root).as_posix()
                child_parent = _directory(child.parent)
                if (child_parent.st_dev != created.st_dev
                        or child_parent.st_ino != created_roles[parent_relative]):
                    raise ValueError("Runtime role parent changed during creation.")
            child.mkdir()
            child_info = _directory(child)
            if child_info.st_dev != created.st_dev:
                raise ValueError("Created role crossed a volume boundary.")
            created_roles[relative] = child_info.st_ino
        observed, inode, ids = _directory_evidence(root, volume)
        if inode != created.st_ino or ids != created_roles:
            raise ValueError("Runtime directory identity changed before marker creation.")
        value = {"schema": _SCHEMA, "runtime_id": str(uuid4()), "mode": config.mode,
                 "profile": config.profile, "volume": observed, "root_inode": inode, "directories": ids}
        raw = _encode(value)
        _decode(raw)
        # Write once. Incomplete work is intentionally retained, never cleaned
        # up by guessing ownership after a failure.
        with (root / _MARKER).open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        return cls.open(root, value["runtime_id"], config, development_mode=True)

    @classmethod
    def open(cls, target, expected_id, expected_config, *, development_mode=False):
        _dev(development_mode)
        _uuid(expected_id)
        if type(expected_config) is not RuntimeConfig:
            raise ValueError("Exact reviewed runtime configuration required.")
        root = Path(target)
        _directory(root)
        raw, marker_identity = _read_marker(root / _MARKER)
        value = _decode(raw)
        if value["runtime_id"] != expected_id:
            raise ValueError("Selected runtime ID differs from the expected receipt.")
        if RuntimeConfig(value["mode"], value["profile"]) != expected_config:
            raise ValueError("Runtime configuration differs from the expected receipt.")
        self = cls.__new__(cls)
        self._root, self._raw, self._marker_identity = root, raw, marker_identity
        self._value = value
        self._check()
        return self

    @property
    def root(self):
        return self._root

    @property
    def runtime_id(self):
        return self._value["runtime_id"]

    @property
    def config(self):
        self._check()
        return RuntimeConfig(self._value["mode"], self._value["profile"])

    def _check(self):
        value = self._value
        volume, inode, dirs = _directory_evidence(self._root, value["volume"])
        if volume != value["volume"] or inode != value["root_inode"] or dirs != value["directories"]:
            raise ValueError("Runtime root or role directory identity changed.")
        raw, identity = _read_marker(self._root / _MARKER)
        if raw != self._raw or identity != self._marker_identity:
            raise ValueError("Runtime configuration or marker identity changed; reopen explicitly.")
        # Recheck the root once more after reading the marker.
        if _directory(self._root).st_ino != inode or _volume(self._root) != volume:
            raise ValueError("Runtime root changed after marker observation.")

    def checked_path(self, role):
        if type(role) is not str or role not in dict(_ROLES):
            raise ValueError("Unknown runtime path role.")
        self._check()
        return self._root / dict(_ROLES)[role]

    def create_fixture_run(self, *, confirmed=False):
        """New generated run under work; never tempfile's implicit host path."""
        if confirmed is not True:
            raise PermissionError("Explicit generated run creation required.")
        parent = self.checked_path("work")
        path = Path(mkdtemp(prefix="gam-runtime-run-", dir=parent))
        self._check()
        if _directory(path).st_dev != _directory(parent).st_dev or path.parent != parent:
            raise ValueError("Generated run is outside the guarded runtime work directory.")
        return path
