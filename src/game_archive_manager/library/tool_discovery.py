"""Explicit, bounded Windows tool discovery using the proven no-follow inventory."""
from pathlib import PureWindowsPath
import re

from .archive_inventory import InventoryScope
from .drive_identity import VolumeObservation, VolumeSnapshot, reconcile_volumes
from .windows_archive_inventory import _NativeInventoryApi, inventory_windows_archives
from ..core.tool_discovery_record import validate_record

EXTENSIONS = (".exe", ".bat", ".cmd", ".ps1", ".py", ".sh", ".bin", ".rom",
              ".bios", ".firm", ".cia", ".pbp", ".prx", ".elf", ".zip", ".7z", ".3dsx")
_SCRIPT = frozenset((".ps1", ".py", ".bat", ".cmd", ".sh"))
_CONVERTERS = frozenset(("chdman", "ctrtool", "makerom", "3dsconv", "3dsconverter",
                         "3dsimplecia", "3dssimpleciaconverter", "nsui",
                         "newsuperultimateinjector", "gbatocia", "7z", "7za"))
_HOME = frozenset(("godmode9", "boot", "fbi", "luma3ds", "luma", "boot9strap",
                   "safeb9sinstaller", "hshop", "universalupdater"))


def classify_tool(path):
    path = PureWindowsPath(path)
    parts = tuple(re.sub(r"[^a-z0-9]", "", part.casefold()) for part in path.parts[1:])
    stem = re.sub(r"[^a-z0-9]", "", path.stem.casefold())
    suffix = path.suffix.casefold()
    if suffix not in EXTENSIONS:
        return None
    if (any(part in ("ark4", "ark") for part in parts[:-1])
            or stem in ("ark4", "ark4loader", "arkloader", "arklive", "arkcipl")):
        return "ARK-4"
    if any(part == "aos" for part in parts[:-1]) or stem == "aos":
        return "AOS"
    if suffix in (".bin", ".rom", ".bios", ".firm") and (
            suffix == ".bios" or any(part in ("bios", "firmware") for part in parts[:-1])
            or re.fullmatch(r"(scph[0-9]{4,6}|gba(bios)?|nds(bios[79])?|bios[79]|bios)", stem)):
        return "BIOS / firmware"
    if stem in _CONVERTERS and suffix in (".exe", ".py", ".bat", ".cmd", ".sh", ".zip", ".7z"):
        return "Conversion utility"
    if stem in _HOME and suffix in (".firm", ".cia", ".3dsx", ".elf", ".zip", ".7z", ".exe"):
        return "Homebrew / console setup"
    if suffix in _SCRIPT:
        return "Automation script"
    return None


def discover_tools(directory, layout_id, *, confirmed=False, cancelled=None):
    if confirmed is not True:
        raise PermissionError("Explicitly authorize metadata discovery of the selected folder")
    directory = str(PureWindowsPath(directory))
    # InventoryScope checks canonical directory, rejecting whole-volume roots,
    # UNC, traversal, device paths and alternate streams before enumeration.
    from .archive_path_evidence import _canonical_path
    directory = _canonical_path(directory)
    api = _NativeInventoryApi()
    previous = api.begin()
    try:
        drive = directory[:3].upper()
        volume = api.root_volume_id(drive)
    finally:
        api.end(previous)
    view = reconcile_volumes((), VolumeSnapshot((VolumeObservation(volume, (drive,)),), True))
    scope = InventoryScope(directory, volume, EXTENSIONS, max_entries=10000,
                           max_depth=16, max_candidates=2000)
    result = inventory_windows_archives(view, scope, native_inventory_authorized=True,
                                       cancelled=cancelled)
    tools = []
    for evidence in result.candidates:
        category = classify_tool(evidence.observed_path)
        if category:
            tools.append({"path": evidence.observed_path, "category": category,
                          "size_bytes": evidence.size_bytes})
    record = {"format": 1, "layout_id": layout_id, "directory": directory,
              "volume_id": scope.volume_id, "complete": result.complete,
              "entries_seen": result.entries_seen, "tools": tools,
              "issues": [{"path": issue.path, "reason": issue.reason[:1000]} for issue in result.issues]}
    validate_record(record, layout_id)
    return record
