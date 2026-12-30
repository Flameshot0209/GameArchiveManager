"""Owned, metadata-only tool discovery records; never use them to execute files."""
from pathlib import PureWindowsPath
import json
import os
import re
from uuid import uuid4

from .portable_bootstrap import canonical, check_path

FILENAME = "tool-discovery.json"
CATEGORIES = frozenset(("BIOS / firmware", "AOS", "ARK-4", "Conversion utility",
                        "Homebrew / console setup", "Automation script"))
LIMIT = 2 * 1024**2
_GUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)


def _path(value):
    if (type(value) is not str or not 3 < len(value) <= 512
            or any(ord(c) < 32 for c in value) or "/" in value):
        raise ValueError("Invalid recorded tool path")
    path = PureWindowsPath(value)
    if (not path.is_absolute() or not re.fullmatch(r"[A-Za-z]:", path.drive)
            or len(path.parts) < 2 or ".." in path.parts or str(path) != value
            or any(part.endswith((".", " ")) or any(c in '< >:"|?*'.replace(" ", "") for c in part)
                   for part in path.parts[1:])):
        raise ValueError("Invalid recorded tool path")
    return path


def validate_record(record, layout_id):
    if (type(record) is not dict
            or set(record) != {"format", "layout_id", "directory", "volume_id",
                               "complete", "entries_seen", "tools", "issues"}
            or type(record["format"]) is not int or record["format"] != 1
            or type(layout_id) is not str or record["layout_id"] != layout_id
            or not re.fullmatch(r"[0-9a-f]{32}", layout_id)
            or type(record["volume_id"]) is not str or not _GUID.fullmatch(record["volume_id"])
            or type(record["complete"]) is not bool
            or type(record["entries_seen"]) is not int or not 0 <= record["entries_seen"] <= 10000
            or type(record["tools"]) is not list or len(record["tools"]) > min(2000, record["entries_seen"])
            or type(record["issues"]) is not list or len(record["issues"]) > 1
            or record["complete"] != (not record["issues"])):
        raise ValueError("Unknown tool discovery record")
    directory = _path(record["directory"])
    seen = set()
    for entry in record["tools"]:
        if (type(entry) is not dict or set(entry) != {"path", "category", "size_bytes"}
                or type(entry["category"]) is not str or entry["category"] not in CATEGORIES
                or type(entry["size_bytes"]) is not int or not 0 <= entry["size_bytes"] < 2**63):
            raise ValueError("Unknown tool discovery entry")
        path = _path(entry["path"])
        if directory not in path.parents or path in seen:
            raise ValueError("Tool discovery entry lies outside its reviewed directory or is duplicated")
        seen.add(path)
    for issue in record["issues"]:
        if (type(issue) is not dict or set(issue) != {"path", "reason"}
                or type(issue["reason"]) is not str or not 0 < len(issue["reason"]) <= 1000):
            raise ValueError("Unknown tool discovery issue")
        path = _path(issue["path"])
        if path != directory and directory not in path.parents:
            raise ValueError("Tool discovery issue lies outside its reviewed directory")
    raw = canonical(record)
    if len(raw) > LIMIT:
        raise ValueError("Tool discovery record exceeds its bound")
    return raw


def read_record(layout):
    path = layout.root / FILENAME
    if not path.exists() and not path.is_symlink():
        return None, None
    check_path(path, file=True)
    if path.stat().st_size > LIMIT:
        raise ValueError("Tool discovery record exceeds its bound")
    raw = path.read_bytes()
    data = json.loads(raw.decode("ascii"))
    if validate_record(data, layout.layout_id) != raw:
        raise ValueError("Unfamiliar discovery record; retained")
    return data, raw


def save_record(layout, record, expected, *, confirmed=False):
    if confirmed is not True:
        raise PermissionError("Review and confirm saving the metadata inventory")
    raw = validate_record(record, layout.layout_id)
    if read_record(layout)[1] != expected:
        raise ValueError("Saved tool discovery changed; reopen before saving")
    path = layout.root / FILENAME
    pending = layout.root / ("tool-discovery-" + uuid4().hex + ".pending")
    with pending.open("xb") as handle:
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        if read_record(layout)[1] != expected:
            raise ValueError("Saved tool discovery changed during publication")
        if expected is None:
            if os.name == "nt":
                pending.rename(path)
            else:
                os.link(pending, path)
                pending.unlink()
        else:
            os.replace(pending, path)
    finally:
        if pending.exists() and not pending.is_symlink():
            if check_path(pending, file=True).read_bytes() == raw:
                pending.unlink()
    return raw
