"""Pure sync journal validation shared by the live application and detached maintenance."""
from hashlib import sha256
import json
import re

from .application_layout import ApplicationLayout
from .portable_bootstrap import canonical, check_path, inventory
from .package_maintenance import _digest

_NAMES = ("library", "artwork")


_ID = re.compile(r"[0-9a-f]{32}")


_HASH = re.compile(r"[0-9a-f]{64}")


_HISTORY = "sync-history"


_PLAN = "plan.json"


_FINISHED = {"committed", "rolled-back"}


def _exists(path):
    return path.exists() or path.is_symlink()


def _marker(root, mode):
    path = check_path(root / "layout.json", file=True)
    if path.stat().st_size > 4096:
        raise ValueError("Invalid sync layout marker")
    data = json.loads(path.read_text(encoding="utf-8"))
    if (type(data) is not dict or set(data) != {"format","mode","layout_id"}
            or type(data["format"]) is not int or data["format"] != 1
            or data["mode"] != mode or mode not in ("standard","portable")
            or not isinstance(data["layout_id"], str) or not _ID.fullmatch(data["layout_id"])):
        raise ValueError("Sync layout identity differs")
    return ApplicationLayout(root, mode, data["layout_id"])


def _evidence(path):
    if not _exists(path):
        return None
    check_path(path)
    if not any(path.iterdir()):
        return {"entries":0,"bytes":0,"sha256":sha256(canonical([])).hexdigest()}
    return inventory(path)


def _valid_evidence(value):
    return (type(value) is dict and set(value) == {"entries","bytes","sha256"}
            and type(value["entries"]) is int and value["entries"] >= 0
            and type(value["bytes"]) is int and value["bytes"] >= 0
            and isinstance(value["sha256"], str) and _HASH.fullmatch(value["sha256"]))


def _read_plan(layout, txn):
    txn = check_path(txn)
    path = check_path(txn / _PLAN, file=True)
    if path.stat().st_size > 16384:
        raise ValueError("Oversized sync journal")
    raw = path.read_bytes()
    doc = json.loads(raw.decode("ascii"))
    keys = {"format","layout_id","mode","transaction","source_id","source_state","old_state","generation","old","new"}
    if type(doc) is dict and doc.get("format")==2:
        keys.add("result_state")
    if (type(doc) is not dict or set(doc) != keys or canonical(doc) != raw or type(doc["format"]) is not int
            or doc["format"] not in (1,2) or doc["layout_id"] != layout.layout_id or doc["mode"] != layout.mode
            or not isinstance(doc["transaction"], str) or not _ID.fullmatch(doc["transaction"])
            or txn.name != "sync-" + doc["transaction"] or not isinstance(doc["source_id"], str)
            or not _ID.fullmatch(doc["source_id"]) or doc["source_id"] == layout.layout_id
            or not all(isinstance(doc[k],str) and _HASH.fullmatch(doc[k]) for k in ("source_state","old_state",*(("result_state",) if doc["format"]==2 else ())))
            or type(doc["generation"]) is not int or not 2 <= doc["generation"] < 2**63
            or any(type(doc[k]) is not dict or set(doc[k]) != set(_NAMES)
                   or not all(_valid_evidence(v) for v in doc[k].values()) for k in ("old","new"))):
        raise ValueError("Unrecognized cross-edition sync journal")
    entries = {p.name for p in txn.iterdir()}
    if not {"old","new",_PLAN} <= entries or entries - {"old","new",_PLAN,"commit-ready","rollback-ready",*_FINISHED}:
        raise ValueError("Unknown sync transaction contents")
    markers = entries & _FINISHED
    if len(markers) > 1:
        raise ValueError("Conflicting sync outcomes")
    expected_markers = ({"commit-ready","rollback-ready"} if not markers
                        else ({"committed","rollback-ready"} if "committed" in markers
                              else {"rolled-back","commit-ready"}))
    if entries != {"old","new",_PLAN,*expected_markers}:
        raise ValueError("Sync transaction marker set differs")
    for name in expected_markers:
        marker = check_path(txn / name)
        if any(marker.iterdir()):
            raise ValueError("Unexpected sync marker contents")
    for name in ("old","new"):
        part = _marker(check_path(txn / name), layout.mode)
        if part.layout_id != layout.layout_id or {p.name for p in part.root.iterdir()} - {"layout.json",*_NAMES}:
            raise ValueError("Unfamiliar sync snapshot")
    outcome = next(iter(markers), None)
    if outcome:
        filled, empty = ("old","new") if outcome == "committed" else ("new","old")
        if ({p.name for p in (txn/filled).iterdir()} != {"layout.json",*_NAMES}
                or {p.name for p in (txn/empty).iterdir()} != {"layout.json"}):
            raise ValueError("Completed sync transaction directory state differs")
    return doc, outcome


def _transactions(layout):
    history = layout.root / _HISTORY
    if not _exists(history):
        return ()
    return tuple((txn, *_read_plan(layout, txn)) for txn in sorted(check_path(history).iterdir()))


def history_removal_entries(layout):
    """Explicit uninstall recognizes only verified backup contents, never unknown files."""
    from .standard_data_removal import _plan
    history=check_path(layout.root/_HISTORY)
    files,dirs=[],[history]
    for txn,doc,outcome in _transactions(layout):
        if outcome is None:
            raise ValueError("Recover interrupted synchronization before removing application data")
        dirs.extend((txn,txn/"old",txn/"new",txn/outcome,
                     txn/("rollback-ready" if outcome=="committed" else "commit-ready")))
        files.append((txn/_PLAN,_digest(txn/_PLAN)))
        retained="old" if outcome=="committed" else "new"
        for part in ("old","new"):
            snap=_marker(txn/part,layout.mode)
            if part==retained:
                if any(_evidence(snap.root/name)!=doc[part][name] for name in _NAMES):
                    raise ValueError("Sync backup evidence differs; retained")
                recognized,subdirs=_plan(snap,library_artwork_only=True)
                files.extend((snap.root/name,digest) for name,digest in recognized.items())
                dirs.extend(snap.root/name for name in subdirs)
            else:
                if {p.name for p in snap.root.iterdir()}!={"layout.json"}:
                    raise ValueError("Unexpected sync backup data; retained")
                files.append((snap.root/"layout.json",_digest(snap.root/"layout.json")))
    return tuple(files),tuple(dirs)
