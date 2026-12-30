"""Read-only installer assessment, not installation or scheduler authority.

Only a selected local drive root is observed. No paths are created, no library
is accessed, no benchmarks or telemetry run. Recommendations are trial values.
"""
from argparse import ArgumentParser
from dataclasses import asdict, dataclass
import ctypes as ct
from ctypes import wintypes as wt
import json
import os
import platform
import sys

from ..library.drive_identity import normalize_drive_root, normalize_relative_path
from ..library.windows_storage_capacity import _NativeCapacityApi
from ..library.windows_volume_provider import _Win32VolumeApi

GIB = 1024 ** 3
MODES = ("standard", "portable")
PROFILES = ("conservative", "balanced", "performance")
KINDS = ("unknown", "unavailable", "removable", "fixed", "remote", "optical", "ramdisk")
TRIAL_BALANCED_TOTAL = 16 * GIB
TRIAL_BALANCED_AVAILABLE = 8 * GIB
TRIAL_BALANCED_CPU = 4


def _optional_uint(value):
    if value is not None and (type(value) is not int or not 0 <= value < 2**64):
        raise ValueError("Invalid hardware or capacity observation.")


def _text(value):
    if value is not None and (type(value) is not str or not value or
                              len(value) > 256 or not value.isprintable()):
        raise ValueError("Invalid hardware description.")


def _description(value):
    value = value.strip() if isinstance(value, str) else None
    return value if value and len(value) <= 256 and value.isprintable() else None


@dataclass(frozen=True)
class HostEvidence:
    system: str | None
    architecture: str | None
    windows_build: int | None
    cpu_model: str | None
    logical_cpus: int | None
    usable_cpus: int | None
    total_memory: int | None
    available_memory: int | None

    def __post_init__(self):
        for x in (self.system, self.architecture, self.cpu_model):
            _text(x)
        for x in (self.windows_build, self.logical_cpus, self.usable_cpus,
                  self.total_memory, self.available_memory):
            _optional_uint(x)
        if any(x == 0 for x in (self.logical_cpus, self.usable_cpus, self.total_memory)):
            raise ValueError("Zero CPU count or total RAM is invalid.")
        if (self.usable_cpus is not None and self.logical_cpus is not None
                and self.usable_cpus > self.logical_cpus):
            raise ValueError("Usable CPU count exceeds host count.")
        if self.available_memory is not None and (self.total_memory is None
                or self.available_memory > self.total_memory):
            raise ValueError("Available RAM exceeds or lacks total RAM evidence.")


@dataclass(frozen=True)
class StorageEvidence:
    root: str
    kind: str
    filesystem: str | None = None
    caller_available: int | None = None
    caller_capacity: int | None = None
    volume_free: int | None = None
    read_only: bool | None = None
    identity_rechecked: bool = False
    issue: str | None = None

    def __post_init__(self):
        object.__setattr__(self, "root", normalize_drive_root(self.root))
        if self.kind not in KINDS:
            raise ValueError("Unknown storage classification.")
        for x in (self.filesystem, self.issue):
            _text(x)
        for x in (self.caller_available, self.caller_capacity, self.volume_free):
            _optional_uint(x)
        if self.read_only is not None and type(self.read_only) is not bool:
            raise ValueError("Invalid read-only observation.")
        if type(self.identity_rechecked) is not bool:
            raise ValueError("Explicit identity observation required.")
        if self.identity_rechecked:
            if (self.kind not in ("fixed", "removable") or self.issue is not None
                    or self.filesystem is None or self.read_only is None
                    or any(x is None for x in (self.caller_available, self.caller_capacity, self.volume_free))
                    or self.caller_available > min(self.caller_capacity, self.volume_free)):
                raise ValueError("Inconsistent local volume observation.")
        elif any(x is not None for x in (self.filesystem, self.read_only, self.caller_available,
                                         self.caller_capacity, self.volume_free)):
            raise ValueError("Unconfirmed volume cannot carry local capacity evidence.")


@dataclass(frozen=True)
class Assessment:
    host: HostEvidence
    storage: StorageEvidence

    def __post_init__(self):
        if type(self.host) is not HostEvidence or type(self.storage) is not StorageEvidence:
            raise ValueError("Exact validated assessment required.")


@dataclass(frozen=True)
class Recommendation:
    mode: str | None
    profile: str
    reasons: tuple[str, ...]
    storage_warnings: tuple[str, ...]


def recommend(assessment):
    """Fixed/removable is an OS class, not media speed or install permission."""
    if type(assessment) is not Assessment:
        raise ValueError("Exact validated assessment required.")
    h, s = assessment.host, assessment.storage
    mode = None
    warnings, reasons = [], []
    if s.identity_rechecked and not s.read_only and s.caller_available > 0:
        mode = "portable" if s.kind == "removable" else "standard"
    if not s.identity_rechecked:
        warnings.append("Selected local volume metadata is unavailable; check the target before installation.")
    if s.read_only:
        warnings.append("The volume reports read-only; installation requires a writable target.")
    if s.caller_available == 0:
        warnings.append("No caller-available free space; review capacity before installation.")
    if s.filesystem and s.filesystem.upper() in ("FAT", "FAT32"):
        warnings.append("FAT/FAT32 has a per-file size limit; large archives may not fit.")
    if h.system != "Windows" or h.windows_build is None or h.architecture is None:
        reasons.append("Windows host or architecture evidence is unavailable.")
    if h.usable_cpus is None or h.usable_cpus < TRIAL_BALANCED_CPU:
        reasons.append("Usable CPU count is limited or unknown for the trial Balanced profile.")
    if h.total_memory is None or h.total_memory < TRIAL_BALANCED_TOTAL:
        reasons.append("Total RAM is limited or unknown for the trial Balanced profile.")
    if h.available_memory is None or h.available_memory < TRIAL_BALANCED_AVAILABLE:
        reasons.append("Available RAM is limited or unknown for the trial Balanced profile.")
    if s.kind != "fixed" or not s.identity_rechecked:
        reasons.append("Storage is removable, unsupported or unconfirmed.")
    if s.read_only is not False or s.caller_available == 0 or s.filesystem is None:
        reasons.append("Writable storage with free space has not been established.")
    elif s.filesystem.upper() not in ("NTFS", "REFS", "EXFAT"):
        reasons.append("Filesystem is not part of the provisional Balanced trial.")
    profile = "conservative" if reasons else "balanced"
    if not reasons:
        reasons.append("Host headroom and fixed-class volume meet provisional trial criteria.")
    warnings.append("Fixed-class storage may be external USB; media speed and filesystem safety are not benchmarked.")
    return Recommendation(mode, profile, tuple(reasons), tuple(warnings))


@dataclass(frozen=True)
class LayoutPreview:
    mode: str
    root: str
    folder: str
    locations: tuple[tuple[str, str], ...]


def preview_layout(root, folder, mode):
    """Lexical proposal only; no checking or creation of filesystem paths."""
    root = normalize_drive_root(root)
    folder = normalize_relative_path(folder)
    if len(folder) > 200 or mode not in MODES:
        raise ValueError("Select a dedicated relative folder and Standard or Portable mode.")
    target = root + folder
    locations = (("Installation folder", target),)
    if mode == "portable":
        locations += tuple((label, target + "\\" + child) for label, child in (
            ("Application and bundled runtime", "app"),
            ("Library, settings and durable journals", "data"),
            ("Download staging", "work\\downloads"),
            ("Extraction staging", "work\\extraction"),
            ("Application-managed archives (default)", "archives"),
            ("Logs", "logs"), ("Caches", "cache"), ("App-owned temporary files", "temp"),
        ))
    return LayoutPreview(mode, root, folder, locations)


class _MemoryStatus(ct.Structure):
    _fields_ = [("length", ct.c_uint32), ("load", ct.c_uint32),
                ("total", ct.c_uint64), ("available", ct.c_uint64),
                ("page_total", ct.c_uint64), ("page_available", ct.c_uint64),
                ("virtual_total", ct.c_uint64), ("virtual_available", ct.c_uint64),
                ("virtual_extended", ct.c_uint64)]


class _SetupWinApi(_NativeCapacityApi):
    """Reuse established GUID-bound native capacity and quiet-error checks."""
    def __init__(self, kernel=None, last_error=None):
        if kernel is None:
            if sys.platform != "win32":
                raise OSError("Windows assessment unavailable on this host.")
            kernel = ct.WinDLL("kernel32", use_last_error=True)
        super().__init__(kernel, last_error)
        bind = _Win32VolumeApi._bind
        self._kind = bind(kernel, "GetDriveTypeW", wt.UINT, wt.LPCWSTR)
        pdword = ct.POINTER(wt.DWORD)
        self._info = bind(kernel, "GetVolumeInformationW", wt.BOOL, wt.LPCWSTR,
                          wt.LPWSTR, wt.DWORD, pdword, pdword, pdword, wt.LPWSTR, wt.DWORD)
        self._memory = bind(kernel, "GlobalMemoryStatusEx", wt.BOOL, ct.POINTER(_MemoryStatus))

    def physical_memory(self):
        state = _MemoryStatus()
        state.length = ct.sizeof(state)
        if not self._memory(ct.byref(state)):
            raise self._error("GlobalMemoryStatusEx")
        if not state.total or state.available > state.total:
            raise ValueError("Invalid physical memory evidence.")
        return state.total, state.available

    def storage(self, root):
        root = normalize_drive_root(root)
        with self.quiet_errors():
            kind_number = self._kind(root)
            if not 0 <= kind_number < len(KINDS):
                raise ValueError("Invalid drive classification.")
            kind = KINDS[kind_number]
            if kind not in ("fixed", "removable"):
                return StorageEvidence(root, kind, issue="Not a confirmed local fixed/removable volume.")
            before = self.root_volume_id(root)
            path = "\\\\?\\Volume{" + before + "}\\"
            fs = ct.create_unicode_buffer(256)
            flags = wt.DWORD()
            # No label or serial requested.
            if not self._info(path, None, 0, None, None, ct.byref(flags), fs, len(fs)):
                raise self._error("GetVolumeInformationW")
            available, total, free = ct.c_uint64(), ct.c_uint64(), ct.c_uint64()
            if not self._free(path, ct.byref(available), ct.byref(total), ct.byref(free)):
                raise self._error("GetDiskFreeSpaceExW")
            if self.root_volume_id(root) != before or self._kind(root) != kind_number:
                raise ValueError("Selected volume changed during metadata observation.")
            return StorageEvidence(root, kind, fs.value, available.value, total.value, free.value,
                                   bool(flags.value & 0x00080000), True)


def _cpu_model():
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r"HARDWARE\DESCRIPTION\System\CentralProcessor\0") as key:
            return _description(winreg.QueryValueEx(key, "ProcessorNameString")[0])
    except (ImportError, OSError):
        return None


def collect(root, *, native_metadata_authorized=False):
    """Only the selected root; failed readings are explicit unknowns."""
    if native_metadata_authorized is not True:
        raise PermissionError("Explicit hardware and selected storage metadata assessment required.")
    root = normalize_drive_root(root)
    system, architecture = _description(platform.system()), _description(platform.machine())
    logical, usable = os.cpu_count(), getattr(os, "process_cpu_count", os.cpu_count)()
    if logical is not None and usable is not None and usable > logical:
        usable = None
    build = sys.getwindowsversion().build if sys.platform == "win32" else None
    model = _cpu_model() if sys.platform == "win32" else None
    total = available = None
    storage = StorageEvidence(root, "unknown", issue="Windows local-volume metadata unavailable.")
    if sys.platform == "win32":
        try:
            api = _SetupWinApi()
        except (OSError, AttributeError):
            api = None
        if api is not None:
            try:
                total, available = api.physical_memory()
            except (OSError, ValueError):
                pass
            try:
                storage = api.storage(root)
            except (OSError, ValueError):
                storage = StorageEvidence(root, "unknown", issue="Selected volume metadata unavailable or changed.")
    return Assessment(HostEvidence(system, architecture, build, model, logical, usable, total, available), storage)


def encode(assessment):
    if type(assessment) is not Assessment:
        raise ValueError("Exact validated assessment required.")
    return json.dumps(asdict(assessment), sort_keys=True, ensure_ascii=True, separators=(",", ":"))


def decode(data, *, expected_root):
    """Validate bounded child process result before displaying recommendations."""
    if type(data) is not bytes or not 0 < len(data) <= 16384:
        raise ValueError("Invalid hardware assessment output length.")
    def unique(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError("Repeated assessment field.")
            obj[key] = value
        return obj
    value = json.loads(data, object_pairs_hook=unique)
    if type(value) is not dict or set(value) != {"host", "storage"}:
        raise ValueError("Invalid hardware assessment output.")
    try:
        if set(value["host"]) != set(HostEvidence.__dataclass_fields__) or set(value["storage"]) != set(StorageEvidence.__dataclass_fields__):
            raise ValueError("Incomplete assessment fields.")
        assessment = Assessment(HostEvidence(**value["host"]), StorageEvidence(**value["storage"]))
    except TypeError as exc:
        raise ValueError("Invalid hardware assessment fields.") from exc
    if assessment.storage.root != normalize_drive_root(expected_root):
        raise ValueError("Hardware assessment is for a different selected drive.")
    return assessment


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True)
    parser.add_argument("--native-metadata-authorized", action="store_true", required=True)
    args = parser.parse_args(argv)
    try:
        print(encode(collect(args.root, native_metadata_authorized=args.native_metadata_authorized)))
    except (ValueError, PermissionError, OSError) as exc:
        parser.exit(1, f"Assessment refused: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
