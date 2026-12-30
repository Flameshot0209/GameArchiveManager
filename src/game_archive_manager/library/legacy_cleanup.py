"""One-time explicit cleanup of independently identified abandoned partials.

No suffix-only detection, scanning, automatic deletion, or adoption of old
browser data. An exact authorized replacement job and durable consent receipt
must exist before the exclusive reviewed native handle can be disposed.
"""
from contextlib import closing,contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import json
import re
from time import monotonic

from ..core.application_layout import ApplicationLayout
from ..core.portable_bootstrap import canonical
from ..core.tool_discovery_record import _path
from .archive_path_evidence import LocatedArchiveEvidence
from .drive_identity import ArchiveLocation
from .existing_archive import verified_file,_table
from .verified_copy import exact_file,inspect_folder,_folder_guard,_guid
from .windows_path_metadata import _INVALID,_FLAGS,_OPEN_EXISTING
from .pipeline_archive import _check_path
from .managed_tools import _write_marker

NAME="legacy-cleanup"
PARTIAL=(".part",".crdownload",".download",".partial")
HEX=re.compile("[0-9a-f]{64}")


@dataclass(frozen=True)
class LegacyReview:
    layout_id:str
    version_id:str
    title:str
    platform:str
    edition:str
    url:str
    full_size:int
    full_sha256:str
    candidate:LocatedArchiveEvidence
    digest:str
    provenance:str


def eligible(session,platform):
    if session.profile_restart_required:
        return ()
    return tuple(release for row,release in session.prepare(platform)
                 if release is not None and row.status=="pending"
                 and not release.package_members and release.expected_download_bytes
                 and release.expected_zip_sha256)


def _release(session,platform,version_id):
    rows=[r for r in eligible(session,platform) if r.version_id==version_id]
    if len(rows)!=1:
        raise ValueError("Exact pending release with authorized source, full size and digest required")
    return rows[0]


def _scope(session,path):
    if ApplicationLayout._open(session.layout.root,session.layout.mode,create=False)!=session.layout:
        raise ValueError("Application layout changed")
    path=_check_path(path,file=True)
    forbidden=[session.layout.root]
    if session.destination is not None:forbidden.append(session.destination)
    if session.external_staging is not None:forbidden.append(session.external_staging)
    if any(root==path or root in path.parents for root in forbidden):
        raise ValueError("Legacy cleanup cannot touch application data, current staging or archive output")
    if path.suffix.casefold() not in PARTIAL or not path.stem:
        raise ValueError("Only explicitly documented abandoned partial-download filenames are eligible")
    return path


def _no_archive(db,candidate):
    path=Path(candidate.observed_path)
    for row in db.execute("SELECT file_path FROM digital_records WHERE origin='application'"):
        old=Path(row[0])
        if old==path or old in path.parents or path in old.parents:
            raise ValueError("File is in or overlaps a registered archive; never delete")
    if _table(db) and db.execute("SELECT 1 FROM existing_archive_locations WHERE volume_id=? AND (file_id=? OR relative_path=? COLLATE NOCASE)",
        (candidate.location.volume_id,candidate.file_id,candidate.location.relative_path)).fetchone():
        raise ValueError("File is a registered archive identity; never delete")


def review_partial(session,platform,version_id,path,*,previous_url,previous_size,previous_sha256,
                   provenance,confirmed=False,cancelled=None,progress=None):
    if confirmed is not True:
        raise PermissionError("Explicit authorization to review the selected partial required")
    release=_release(session,platform,version_id)
    if (previous_url!=release.url or type(previous_size) is not int or not 0<previous_size<release.expected_download_bytes
            or not isinstance(previous_sha256,str) or not HEX.fullmatch(previous_sha256.lower())
            or previous_sha256.lower()==release.expected_zip_sha256.lower()
            or not isinstance(provenance,str) or not 10<=len(provenance.strip())<=2000):
        raise ValueError("Prior download evidence must match this authorized release and identify an incomplete file")
    candidate=exact_file(_scope(session,path))
    if candidate.size_bytes!=previous_size:
        raise ValueError("Selected partial size differs from independent previous-download evidence")
    with closing(session.digital._connect()) as db:_no_archive(db,candidate)
    with verified_file(candidate,cancelled=cancelled,progress=progress) as (digest,check):
        if digest!=previous_sha256.lower():raise ValueError("Partial SHA-256 differs from prior evidence")
        check()
        return LegacyReview(session.layout.layout_id,version_id,release.title,platform,release.edition,
                            release.url,release.expected_download_bytes,release.expected_zip_sha256.lower(),
                            candidate,digest,provenance.strip())


def _record(review):
    c=review.candidate
    return {"format":1,"layout_id":review.layout_id,"version_id":review.version_id,
            "title":review.title,"platform":review.platform,"edition":review.edition,
            "url":review.url,"full_size":review.full_size,"full_sha256":review.full_sha256,
            "path":c.observed_path,"volume_id":c.location.volume_id,"relative_path":c.location.relative_path,
            "file_id":c.file_id,"modified_token":c.modified_token,"size_bytes":c.size_bytes,
            "sha256":review.digest,"provenance":review.provenance}


def _validate(record,layout_id):
    if (type(record) is not dict or set(record)!={"format","layout_id","version_id","title","platform","edition",
            "url","full_size","full_sha256","path","volume_id","relative_path","file_id","modified_token",
            "size_bytes","sha256","provenance"} or type(record["format"]) is not int or record["format"]!=1
            or record["layout_id"]!=layout_id or any(not isinstance(record[k],str) for k in
            ("version_id","title","platform","edition","url","path","volume_id","relative_path",
             "file_id","modified_token","sha256","full_sha256","provenance"))
            or not all(0<len(record[k])<=2048 for k in ("version_id","title","platform","url","modified_token"))
            or not 10<=len(record["provenance"])<=2000
            or not HEX.fullmatch(record["sha256"]) or not HEX.fullmatch(record["full_sha256"])
            or record["sha256"]==record["full_sha256"]
            or not re.fullmatch("[0-9a-f]{16}:[0-9a-f]{32}",record["file_id"])
            or type(record["full_size"]) is not int or type(record["size_bytes"]) is not int
            or not 0<record["size_bytes"]<record["full_size"]<=2**50):
        raise ValueError("Unknown legacy cleanup receipt")
    path=_path(record["path"])
    loc=ArchiveLocation(record["volume_id"],record["relative_path"])
    if str(path)[3:]!=loc.relative_path or path.suffix.casefold() not in PARTIAL:
        raise ValueError("Invalid legacy cleanup path")
    return canonical(record)


def _root(layout):
    root=_check_path(layout.root/NAME)
    if root.exists() and not root.is_dir():raise ValueError("Legacy receipt root is not a directory")
    return root


def _read(path):
    path=_check_path(path,file=True)
    if path.stat().st_size>32768:raise ValueError("Oversized legacy receipt")
    raw=path.read_bytes()
    data=json.loads(raw.decode("ascii"))
    if canonical(data)!=raw:raise ValueError("Unfamiliar legacy receipt encoding")
    return data,raw


def _marker(path,value):
    raw=canonical(value)
    if path.exists() or path.is_symlink():
        if _read(path)[1]!=raw:raise ValueError("Conflicting legacy cleanup receipt")
    else:_write_marker(path,raw)
    return raw


def _intent(layout,record):
    raw=_validate(record,layout.layout_id);key=sha256(raw).hexdigest()
    root=_root(layout);root.mkdir(exist_ok=True)
    folder=_check_path(root/key)
    if not folder.exists():
        folder.mkdir()
        _marker(folder/"approved.json",record)
    if _read(folder/"approved.json")[1]!=raw:
        raise ValueError("Legacy cleanup approval changed")
    if any(path.name not in {"approved.json","queued.json","deleted.json"} for path in folder.iterdir()):
        raise ValueError("Unknown legacy receipt files retained")
    if (folder/"deleted.json").exists() or (folder/"deleted.json").is_symlink():
        raise ValueError("This exact cleanup has an existing result; review receipts")
    return folder


def _job(session,release):
    request=session._request(release)
    if not session.destination_binding or session.profile_restart_required:
        raise ValueError("Current authorized acquisition destination required")
    for job in session.pipeline.jobs():
        ids={job.version_id}|{m["version_id"] for m in job.request.get("package",{}).get("members",[])}
        if release.version_id in ids:
            if (job.version_id!=release.version_id or job.request!=request or job.stage!="download"
                    or job.state!="pending" or job.receipts):
                raise ValueError("An incompatible or already advanced replacement job exists; review Acquisition")
            return job
    return session.pipeline.enqueue(release.version_id,request)


@contextmanager
def _exclusive_partial(candidate,*,cancelled=None,progress=None):
    path=candidate.observed_path
    parent=Path(path).parent
    with _folder_guard(parent) as (folder,api,_,parent_check):
        if folder.volume_id!=candidate.location.volume_id:
            raise ValueError("Partial volume changed")
        handle=api._open(_guid(folder.volume_id,path),0x80010080,0,None,_OPEN_EXISTING,_FLAGS,None)
        if handle in (None,0,_INVALID):raise api._error("Open exact abandoned partial exclusively")
        try:
            initial=api.ordinary_single(handle,folder.volume_id,path[3:])
            if (initial.file_id,initial.size_bytes,initial.modified_token)!=(candidate.file_id,candidate.size_bytes,candidate.modified_token):
                raise ValueError("Partial changed after review")
            digest=sha256();count=0;last=monotonic()
            for chunk in api.chunks(handle):
                if cancelled and cancelled():raise ValueError("Cleanup cancelled")
                count+=len(chunk)
                if count>candidate.size_bytes:raise ValueError("Partial grew")
                digest.update(chunk)
                if progress and (count==candidate.size_bytes or monotonic()-last>=.5):
                    progress(count,candidate.size_bytes);last=monotonic()
            def check():
                parent_check()
                if (count!=candidate.size_bytes or api.ordinary_single(handle,folder.volume_id,path[3:])!=initial
                        or (cancelled and cancelled())):
                    raise ValueError("Partial changed or cleanup cancelled")
            check()
            yield digest.hexdigest(),check,lambda:api.discard(handle)
        finally:
            api.close_component(handle)


def cleanup(session,review,*,confirmed=False,cancelled=None,progress=None):
    if confirmed is not True:
        raise PermissionError("Explicit consent to delete this exact partial and queue its replacement required")
    if type(review) is not LegacyReview or type(review.candidate) is not LocatedArchiveEvidence:
        raise ValueError("Exact reviewed legacy evidence required")
    record=_record(review);_validate(record,session.layout.layout_id)
    with session.archive_review_operation():
        release=_release(session,review.platform,review.version_id)
        if (release.title,release.edition,release.url,release.expected_download_bytes,release.expected_zip_sha256.lower())!=(
                review.title,review.edition,review.url,review.full_size,review.full_sha256):
            raise ValueError("Authorized replacement changed after review")
        candidate=review.candidate
        if exact_file(_scope(session,candidate.observed_path),expected_volume=candidate.location.volume_id)!=candidate:
            raise ValueError("Legacy partial changed after review")
        with closing(session.digital._connect()) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                if _release(session,review.platform,review.version_id)!=release:
                    raise ValueError("Library or authorized source changed before cleanup")
                _no_archive(db,candidate)
                with _exclusive_partial(candidate,cancelled=cancelled,progress=progress) as (digest,check,delete):
                    if digest!=review.digest:raise ValueError("Partial digest changed")
                    check()
                    folder=_intent(session.layout,record)
                    job=_job(session,release)
                    _marker(folder/"queued.json",{"format":1,"job_id":job.job_id})
                    # Keep the durable replacement even if erasing this handle fails.
                    check()
                    delete()
        _marker(folder/"deleted.json",{"format":1,"job_id":job.job_id})
        return job.job_id


def receipts(layout):
    root=_root(layout)
    if not root.exists():return ()
    rows=[]
    for folder in sorted(root.iterdir()):
        _check_path(folder)
        if not folder.is_dir() or not HEX.fullmatch(folder.name):
            raise ValueError("Unknown legacy cleanup receipt directory")
        record,raw=_read(folder/"approved.json")
        if _validate(record,layout.layout_id)!=raw or sha256(raw).hexdigest()!=folder.name:
            raise ValueError("Legacy cleanup approval identity differs")
        if any(p.name not in {"approved.json","queued.json","deleted.json"} for p in folder.iterdir()):
            raise ValueError("Unfamiliar legacy cleanup contents retained")
        entries=[(folder/"approved.json",sha256(raw).hexdigest())]
        job_id=None;status="Approved intent; no deletion confirmed"
        for name in ("queued.json","deleted.json"):
            path=folder/name
            if not path.exists() and not path.is_symlink():continue
            value,raw=_read(path)
            if (type(value) is not dict or set(value)!={"format","job_id"} or type(value["format"]) is not int
                    or value["format"]!=1 or not isinstance(value["job_id"],str)
                    or not re.fullmatch("[0-9a-f]{32}",value["job_id"])
                    or name=="deleted.json" and value["job_id"]!=job_id):
                raise ValueError("Unknown legacy cleanup result")
            job_id=value["job_id"];entries.append((path,sha256(raw).hexdigest()))
            status="Replacement queued; deletion not confirmed" if name=="queued.json" else "Exact partial deleted; replacement queued"
        rows.append((record,job_id,status,entries,folder))
    return tuple(rows)


def removal_entries(layout):
    rows=receipts(layout)
    return tuple(item for row in rows for item in row[3]),(_root(layout),*(row[4] for row in rows))
