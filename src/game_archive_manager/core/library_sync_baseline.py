"""Cross-edition sync identity and conflict detection for closed state.

A clone records its common ancestor on the new edition only. An eventual
synchronization may advance that relationship, never reset it blindly.
"""
from contextlib import closing
from hashlib import sha256
import json
import os
import re
import sqlite3

from .portable_bootstrap import canonical, check_path

_FILENAME_BASELINES = "sync-baselines.json"
_ID = re.compile(r"[0-9a-f]{32}")
_HASH = re.compile(r"[0-9a-f]{64}")


def _cell(value):
    if value is None:
        return ["null"]
    if type(value) is bytes:
        return ["blob", len(value), sha256(value).hexdigest()]
    if type(value) is float:
        return ["float", value.hex()]
    if type(value) is int:
        return ["integer", value]
    if type(value) is str:
        return ["text", value]
    raise ValueError("Unrecognized library value")


def _rows(db, table):
    # Exact schema has already been validated; quote the identifier anyway.
    quoted = '"' + table.replace('"', '""') + '"'
    return sorted(sha256(canonical([_cell(value) for value in row])).hexdigest()
                  for row in db.execute("SELECT * FROM " + quoted))


def logical_state(layout):
    """Hash catalog and artwork history, independent of page layout and cache identity."""
    from .library_clone import _library, _artwork
    from ..library.persistent_artwork_cache import _FILENAME
    library = check_path(layout.library_database(), file=True)
    _library(library)
    digest = sha256(b"GAM cross-edition catalog state v1\n")
    with closing(sqlite3.connect(library.as_uri()+"?mode=ro&immutable=1", uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        schema = tuple(db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"))
        digest.update(canonical(schema))
        for kind, name, _, _ in schema:
            if kind == "table":
                digest.update(canonical([name, _rows(db,name)]))
    artwork = layout.artwork_directory() / _FILENAME
    rows = [[], []]
    if artwork.exists() or artwork.is_symlink():
        check_path(artwork, file=True)
        _artwork(artwork, layout.layout_id)
        with closing(sqlite3.connect(artwork.as_uri()+"?mode=ro&immutable=1", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            rows = [_rows(db, name) for name in ("images", "assignments")]
    digest.update(canonical(["artwork", rows]))
    return digest.hexdigest()


def read_baselines(layout):
    path = layout.directory("library") / _FILENAME_BASELINES
    empty = {"format":1, "layout_id":layout.layout_id, "peers":{}}
    if not path.exists() and not path.is_symlink():
        return empty
    path = check_path(path, file=True)
    if path.stat().st_size > 1024*1024:
        raise ValueError("Sync relationship receipt exceeds bounds")
    raw = path.read_bytes()
    obj = json.loads(raw.decode("ascii"))
    if (type(obj) is not dict or set(obj) != set(empty) or type(obj["format"]) is not int
            or obj["format"] != 1 or obj["layout_id"] != layout.layout_id or canonical(obj) != raw
            or type(obj["peers"]) is not dict or len(obj["peers"]) > 2048):
        raise ValueError("Unrecognized sync relationship receipt")
    for peer, record in obj["peers"].items():
        if (not isinstance(peer,str) or not _ID.fullmatch(peer) or peer == layout.layout_id
                or type(record) is not dict or set(record) != {"generation", "state"}
                or type(record["generation"]) is not int or not 1 <= record["generation"] < 2**63
                or not isinstance(record["state"],str) or not _HASH.fullmatch(record["state"])):
            raise ValueError("Unrecognized sync relationship record")
    return obj


def record_clone_origin(source, target):
    if source.layout_id == target.layout_id:
        raise ValueError("Clone must have a new layout identity")
    state = logical_state(source)
    if logical_state(target) != state:
        raise ValueError("Cloned logical library or artwork differs from its source")
    doc = {"format":1,"layout_id":target.layout_id,
           "peers":{source.layout_id:{"generation":1,"state":state}}}
    path = target.directory("library") / _FILENAME_BASELINES
    with path.open("xb") as output:
        output.write(canonical(doc))
        output.flush()
        os.fsync(output.fileno())
    if read_baselines(target) != doc:
        raise ValueError("Clone sync identity was not recorded")
    return state


def compare_for_pull(source, target):
    """Conservative fast-forward decision; does not change either edition."""
    if source.mode == target.mode or source.layout_id == target.layout_id:
        raise ValueError("Choose separate opposite GAM editions")
    source_state, target_state = logical_state(source), logical_state(target)
    left = read_baselines(source)["peers"].get(target.layout_id)
    right = read_baselines(target)["peers"].get(source.layout_id)
    candidates = [record for record in (left, right) if record is not None]
    best = max(candidates,key=lambda record:record["generation"]) if candidates else None
    if left and right and left["generation"] == right["generation"] and left["state"] != right["state"]:
        raise ValueError("Sync relationship history disagrees")
    if source_state == target_state:
        return "same", source_state, target_state, best
    if best is None:
        return "unrelated", source_state, target_state, best
    if target_state == best["state"]:
        return "fast-forward", source_state, target_state, best
    if source_state == best["state"]:
        return "target-newer", source_state, target_state, best
    return "conflict", source_state, target_state, best
