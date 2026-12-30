"""User-approved, relocatable managed copies of existing tools; never execute."""
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import uuid4
import json
import os
import re

from ..core.application_layout import ApplicationLayout
from ..core.tool_discovery_record import validate_record,CATEGORIES,_path
from ..core.portable_bootstrap import canonical
from .tool_discovery import classify_tool
from .verified_copy import exact_file,inspect_folder,copied_file
from .existing_archive import verified_file
from .pipeline_archive import _check_path,_safe_name
from .drive_identity import ArchiveLocation

NAME="managed-tools"
MARKER=".gam-tool.json"


@dataclass(frozen=True)
class ToolReview:
    layout_id:str
    category:str
    candidate:object
    digest:str


def _layout(layout):
    if ApplicationLayout._open(layout.root,layout.mode,create=False)!=layout:
        raise ValueError("Application layout changed")
    return layout


def review_tool(layout, inventory, entry, *, confirmed=False, cancelled=None, progress=None):
    if confirmed is not True:
        raise PermissionError("Explicit approval to hash the selected tool is required")
    _layout(layout)
    validate_record(inventory,layout.layout_id)
    if not inventory["complete"] or entry not in inventory["tools"]:
        raise ValueError("Select an exact item from a complete inventory")
    path=_check_path(entry["path"],file=True)
    if path==layout.root or layout.root in path.parents:
        raise ValueError("Do not rediscover managed application files")
    if classify_tool(str(path))!=entry["category"]:
        raise ValueError("Tool classification changed")
    candidate=exact_file(path,expected_volume=inventory["volume_id"])
    if candidate.size_bytes!=entry["size_bytes"]:
        raise ValueError("Tool size changed; scan again")
    with verified_file(candidate,cancelled=cancelled,progress=progress) as (digest,check):
        check()
        return ToolReview(layout.layout_id,entry["category"],candidate,digest)


def _record(review):
    from .archive_path_evidence import LocatedArchiveEvidence
    if type(review) is not ToolReview or type(review.candidate) is not LocatedArchiveEvidence:
        raise ValueError("Exact tool review required")
    candidate=review.candidate
    return {"format":1,"layout_id":review.layout_id,"category":review.category,
            "source_path":candidate.observed_path,"volume_id":candidate.location.volume_id,
            "relative_path":candidate.location.relative_path,"file_id":candidate.file_id,
            "modified_token":candidate.modified_token,"size_bytes":candidate.size_bytes,
            "sha256":review.digest,"name":Path(candidate.observed_path).name}


def _validate(value,layout_id):
    if (type(value) is not dict or set(value)!={"format","layout_id","category","source_path",
            "volume_id","relative_path","file_id","modified_token","size_bytes","sha256","name"}
            or type(value["format"]) is not int or value["format"]!=1
            or value["layout_id"]!=layout_id or value["category"] not in CATEGORIES
            or not _safe_name(value["name"]) or not re.fullmatch("[0-9a-f]{64}",value["sha256"])
            or not re.fullmatch("[0-9a-f]{16}:[0-9a-f]{32}",value["file_id"])
            or not isinstance(value["modified_token"],str) or not 0<len(value["modified_token"])<=256
            or type(value["size_bytes"]) is not int or not 0<value["size_bytes"]<=2**50):
        raise ValueError("Unfamiliar managed tool evidence")
    path=_path(value["source_path"])
    loc=ArchiveLocation(value["volume_id"],value["relative_path"])
    if path.name!=value["name"] or str(path)[3:]!=loc.relative_path or classify_tool(str(path))!=value["category"]:
        raise ValueError("Managed tool provenance differs from source")
    return canonical(value)


def _read_marker(path,layout_id):
    path=_check_path(path,file=True)
    if path.stat().st_size>16384:raise ValueError("Oversized managed tool receipt")
    raw=path.read_bytes()
    value=json.loads(raw.decode("ascii"))
    if _validate(value,layout_id)!=raw:
        raise ValueError("Noncanonical managed tool receipt")
    return value,raw


def _key(raw):return sha256(raw).hexdigest()


def _write_marker(path,raw):
    # Exclusive temporary file, no replacement of a pre-existing marker.
    temporary=path.with_name(".gam-receipt-"+uuid4().hex+".pending")
    with temporary.open("xb") as out:
        out.write(raw);out.flush();os.fsync(out.fileno())
    try:
        temporary.rename(path)
    except BaseException:
        # Unfamiliar staged markers are never removed automatically.
        raise


def _root(layout,create=False):
    root=_check_path(_layout(layout).root/NAME)
    if create:
        root.mkdir(exist_ok=True)
    if root.exists() and not root.is_dir():raise ValueError("Managed tools root is not a directory")
    return root


def copy_tool(layout,review,*,confirmed=False,cancelled=None,progress=None):
    if confirmed is not True:
        raise PermissionError("Explicit approval to store a managed copy is required")
    value=_record(review);raw=_validate(value,layout.layout_id)
    source=_check_path(value["source_path"],file=True)
    if layout.root in source.parents:
        raise ValueError("Source must be outside application state")
    if exact_file(source,expected_volume=value["volume_id"])!=review.candidate:
        raise ValueError("Source changed after digest review")
    if cancelled and cancelled():raise ValueError("Copy cancelled")
    root=_root(layout,create=True)
    folder=_check_path(root/_key(raw))
    if not folder.exists():
        folder.mkdir()
        _write_marker(folder/MARKER,raw)
    actual,stored=_read_marker(folder/MARKER,layout.layout_id)
    if stored!=raw:raise ValueError("Managed tool folder belongs to different evidence")
    # An unrecognized file (including interrupted staging) is retained, not
    # treated as a new trusted tool. Other known entries may still be used.
    if any(path.name not in {MARKER,value["name"]} for path in folder.iterdir()):
        raise ValueError("Managed folder contains unrecognized or interrupted files; retained")
    target,_=inspect_folder(folder)
    with copied_file(review.candidate,target,value["name"],review.digest,confirmed=True,
                     reuse_matching=True,cancelled=cancelled,progress=progress) as (result,check):
        check()
        return result.observed_path


def list_managed(layout):
    """Return exact receipts and optional payload paths, never execute or adopt."""
    root=_root(layout)
    if not root.exists():return ()
    result=[]
    for folder in sorted(root.iterdir()):
        _check_path(folder)
        if not folder.is_dir() or not re.fullmatch("[0-9a-f]{64}",folder.name):
            raise ValueError("Unknown managed tool directory; retained")
        record,raw=_read_marker(folder/MARKER,layout.layout_id)
        if _key(raw)!=folder.name:
            raise ValueError("Managed tool receipt identity differs")
        payload=folder/record["name"]
        unknown=tuple(path.name for path in folder.iterdir() if path.name not in {MARKER,record["name"]})
        if payload.exists() or payload.is_symlink():
            _check_path(payload,file=True)
            status="Stored (recheck before use)" if payload.stat().st_size==record["size_bytes"] else "Size changed"
        else:status="Copy incomplete"
        if unknown:status="Unrecognized staged files retained"
        result.append((record,payload,status,folder/MARKER,unknown))
    return tuple(result)


def removal_entries(layout):
    """Strict complete-data removal allowlist; external sources never visited."""
    rows=list_managed(layout)
    root=_root(layout)
    files=[];dirs=[root]
    for record,payload,status,marker,unknown in rows:
        if unknown or status=="Size changed":
            raise ValueError("Unfamiliar managed tool data; retained")
        raw=canonical(record)
        files.append((marker,sha256(raw).hexdigest()))
        dirs.append(marker.parent)
        if payload.exists():
            files.append((payload,record["sha256"]))
    return tuple(files),tuple(dirs)
