"""Owner-authorized, non-destructive console media preparation.
Profiles describe exact local artifacts and compatibility requirements, not
download URLs, executables, formatting or firmware operations.
"""
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import json
import re

from .archive_migration import _external,_check_overlap
from .drive_health import _volume
from .existing_archive import verified_file
from .pipeline_archive import _safe_name,_check_path
from .verified_copy import exact_file,inspect_folder,copied_file,_folder_guard

HEX=re.compile("[0-9a-f]{64}")
FILESYSTEMS={"FAT32","EXFAT","NTFS"}


def _relative(value):
    if not isinstance(value,str) or len(value)>220:
        raise ValueError("Invalid relative media path")
    parts=value.split("/")
    if not 1<=len(parts)<=12 or any(not _safe_name(p) for p in parts):
        raise ValueError("Use ordinary relative media paths; no traversal or reserved names")
    return tuple(parts)


def _text(value,limit):
    return isinstance(value,str) and 0<len(value.strip())<=limit and not any(ord(c)<32 for c in value)


@dataclass(frozen=True)
class Artifact:
    source:str
    target:str
    size:int
    sha256:str


@dataclass(frozen=True)
class Profile:
    console:str
    model:str
    provenance:str
    filesystems:tuple
    artifacts:tuple


def parse_profile(raw):
    if type(raw) is not dict or set(raw)!={"format","console","model","provenance","filesystems","artifacts"} or type(raw["format"]) is not int or raw["format"]!=1:
        raise ValueError("Unsupported media profile")
    if not all(_text(raw[k],n) for k,n in (("console",80),("model",100),("provenance",2000))):
        raise ValueError("Console, exact model and authorized artifact provenance required")
    fs=raw["filesystems"]
    if type(fs) is not list or not 1<=len(fs)<=3 or any(type(f) is not str or f not in FILESYSTEMS for f in fs) or len(set(fs))!=len(fs):
        raise ValueError("List explicitly compatible Windows filesystems")
    artifacts=raw["artifacts"]
    if type(artifacts) is not list or not 1<=len(artifacts)<=256:
        raise ValueError("Supply one to 256 exact authorized artifacts")
    items=[];names={};files=set();dirs=set()
    for row in artifacts:
        if type(row) is not dict or set(row)!={"source","target","size","sha256"}:
            raise ValueError("Exact artifact paths, size and SHA-256 required")
        _relative(row["source"]);parts=_relative(row["target"])
        if type(row["size"]) is not int or not 1<=row["size"]<=2**40 or not isinstance(row["sha256"],str) or not HEX.fullmatch(row["sha256"]):
            raise ValueError("Invalid artifact size or digest")
        for i in range(1,len(parts)+1):
            path="/".join(parts[:i]);key=path.casefold()
            if key in names and names[key]!=path:raise ValueError("Conflicting case-insensitive names")
            names[key]=path
            if i==len(parts):
                if key in files or key in dirs:raise ValueError("Duplicate or conflicting target")
                files.add(key)
            else:
                if key in files:raise ValueError("Conflicting target directory")
                dirs.add(key)
        items.append(Artifact(**row))
    return Profile(raw["console"],raw["model"],raw["provenance"],tuple(fs),tuple(items))


def load_profile(path):
    path=_check_path(path,file=True)
    with path.open("rb") as stream:raw=stream.read(262145)
    if len(raw)>262144:raise ValueError("Media profile too large")
    return parse_profile(json.loads(raw.decode("utf-8-sig")))


def _profile(profile):
    from dataclasses import asdict
    if type(profile) is not Profile:raise ValueError("Exact media profile required")
    raw=asdict(profile);raw["format"]=1;raw["filesystems"]=list(raw["filesystems"]);raw["artifacts"]=list(raw["artifacts"])
    if parse_profile(raw)!=profile:raise ValueError("Profile changed")


def _member(root,path):
    return Path(root).joinpath(*_relative(path))


def _overlap(a,b):
    a=Path(a);b=Path(b)
    return a==b or a in b.parents or b in a.parents


def _exists(path):
    # Broken links and junctions must not be treated as absent.
    try:path.lstat()
    except FileNotFoundError:return False
    return True


@dataclass(frozen=True)
class Entry:
    artifact:Artifact
    source:object
    existing:object


@dataclass(frozen=True)
class MediaReview:
    profile:Profile
    source:object
    target:object
    filesystem:str
    directories:tuple
    entries:tuple
    bytes_needed:int


def _scope(session,source,target):
    source=_external(session,source);target=_external(session,target)
    if _overlap(source,target):raise ValueError("Choose separate source and destination folders")
    if session.destination is not None and _overlap(target,session.destination):
        raise ValueError("Destination overlaps acquisition storage")
    return source,target


def _hash(evidence,artifact,cancelled):
    if evidence.size_bytes!=artifact.size:raise ValueError("Artifact size does not match approved profile")
    with verified_file(evidence,cancelled=cancelled) as (digest,check):
        if digest!=artifact.sha256:raise ValueError("Artifact SHA-256 does not match approved profile")
        check()


def review(session,profile,source,target,*,authorized=False,cancelled=None,progress=None,_verify=True):
    if authorized is not True:raise PermissionError("Explicit authority to copy these artifacts required")
    _profile(profile)
    source,target=_scope(session,source,target)
    src,_=inspect_folder(source,allow_root=True);dst,free=inspect_folder(target,allow_root=True)
    filesystem=_volume(dst)[1].upper()
    if filesystem not in profile.filesystems:
        raise ValueError("Destination filesystem is not listed as compatible with the selected profile")
    directories={};entries=[];needed=0
    with closing(session.digital._connect()) as db:
        for item in profile.artifacts:
            if cancelled and cancelled():raise ValueError("Media review cancelled")
            if filesystem=="FAT32" and item.size>=2**32:
                raise ValueError("Artifact exceeds FAT32 single-file size limit")
            if progress:progress("Reviewing "+item.target)
            final=_member(target,item.target)
            _check_overlap(db,final,set())
            original=exact_file(_member(source,item.source),expected_volume=src.volume_id)
            if original.size_bytes!=item.size:raise ValueError("Source size differs from approved artifact")
            parts=_relative(item.target)
            for i in range(1,len(parts)):
                name="/".join(parts[:i])
                if name not in directories:
                    folder=_member(target,name)
                    if _exists(folder):
                        evidence,_=inspect_folder(folder)
                        if evidence.volume_id!=dst.volume_id:raise ValueError("Target folder crosses volumes")
                        directories[name]=evidence
                    else:directories[name]=None
            existing=None
            if _exists(final):
                existing=exact_file(final,expected_volume=dst.volume_id)
                if existing.size_bytes!=item.size:raise ValueError("Conflicting destination file; no overwrite")
            else:needed+=item.size
            if _verify:
                _hash(original,item,cancelled)
                if existing:_hash(existing,item,cancelled)
            entries.append(Entry(item,original,existing))
    if needed>free:raise ValueError("Insufficient destination free space")
    if inspect_folder(source,allow_root=True)[0]!=src or inspect_folder(target,allow_root=True)[0]!=dst or _volume(dst)[1].upper()!=filesystem:
        raise ValueError("Selected folder or filesystem changed")
    return MediaReview(profile,src,dst,filesystem,tuple(sorted(directories.items(),key=lambda x:(x[0].count("/"),x[0]))),tuple(entries),needed)


def prepare(session,plan,*,confirmed=False,cancelled=None,progress=None):
    if confirmed is not True:raise PermissionError("Explicit approval of reviewed destinations required")
    if type(plan) is not MediaReview:raise ValueError("Exact reviewed media plan required")
    with session.archive_review_operation():
        fresh=review(session,plan.profile,plan.source.path,plan.target.path,authorized=True,
            cancelled=cancelled,progress=progress,_verify=False)
        if fresh!=plan:raise ValueError("Artifacts or selected media changed; review again")
        # Verify the entire source and all existing targets before any writes.
        for entry in plan.entries:
            _hash(entry.source,entry.artifact,cancelled)
            if entry.existing:_hash(entry.existing,entry.artifact,cancelled)
        folders={"":plan.target};published=[]
        with _folder_guard(plan.target.path,plan.target,allow_root=True) as (_,_,_,root_check):
            for name,evidence in plan.directories:
                if cancelled and cancelled():raise ValueError("Media preparation cancelled; matching completed files may be reused")
                path=_member(plan.target.path,name)
                parent=folders[name.rpartition("/")[0]]
                with _folder_guard(parent.path,parent,allow_root=True) as (_,_,_,parent_check):
                    if evidence is None:
                        # No exist_ok: a newly appeared path requires a new review.
                        path.mkdir()
                        evidence,_=inspect_folder(path)
                    else:
                        if inspect_folder(path)[0]!=evidence:raise ValueError("Destination directory changed")
                    if evidence.volume_id!=plan.target.volume_id:raise ValueError("Destination volume changed")
                    parent_check();root_check();folders[name]=evidence
            for entry in plan.entries:
                if cancelled and cancelled():raise ValueError("Media preparation cancelled; matching completed files may be reused")
                item=entry.artifact
                if progress:progress("Copying and verifying "+item.target)
                folder=folders[item.target.rpartition("/")[0]]
                target=_member(plan.target.path,item.target)
                if entry.existing is not None and exact_file(target,expected_volume=plan.target.volume_id)!=entry.existing:
                    raise ValueError("Previously matching target changed")
                with copied_file(entry.source,folder,target.name,item.sha256,confirmed=True,
                    reuse_matching=entry.existing is not None,cancelled=cancelled,allow_root=True) as (result,check):
                    check();root_check();published.append((item,result))
            if _volume(plan.target)[1].upper()!=plan.filesystem:raise ValueError("Target filesystem changed")
            # Independent final verification of all exact artifact bytes.
            for item,result in published:
                if progress:progress("Final verification: "+item.target)
                if exact_file(result.observed_path,expected_volume=plan.target.volume_id)!=result:
                    raise ValueError("Prepared media changed before final verification")
                _hash(result,item,cancelled)
            root_check()
        return tuple(result.observed_path for _,result in published)
