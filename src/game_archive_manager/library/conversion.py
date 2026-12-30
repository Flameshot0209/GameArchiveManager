"""Explicit profile-driven conversion of a verified archive to a separate
derived file. No official converter binaries, flags, keys or BIOS are bundled.
An approved tool is executed as trusted local code, not as a sandbox.
"""
from contextlib import closing
from dataclasses import dataclass,asdict
from pathlib import Path
from uuid import uuid4
import json
import re

from ..core.portable_bootstrap import canonical
from .archive_migration import _external,_check_overlap
from .existing_archive import verified_file
from .managed_tools import list_managed,_write_marker
from .pipeline_archive import _check_path,_safe_name
from .verified_copy import exact_file,inspect_folder,copied_file,_folder_guard
from .conversion_process import run_job

HEX=re.compile("[0-9a-f]{64}")
_LITERAL=re.compile(r"[A-Za-z0-9_+.-][A-Za-z0-9_+=.-]{0,100}")
COMPATIBLE={"3DS":{".cci",".3ds"},"GBA":{".gba"}}


@dataclass(frozen=True)
class ConversionProfile:
    name:str
    platform:str
    input_extension:str
    output_extension:str
    tool_sha256:str
    arguments:tuple
    provenance:str
    max_output_bytes:int
    timeout_seconds:int


def parse_profile(value):
    fields={"format","name","platform","input_extension","output_extension","tool_sha256","arguments",
            "provenance","max_output_bytes","timeout_seconds"}
    if type(value) is not dict or set(value)!=fields or type(value["format"]) is not int or value["format"]!=1:
        raise ValueError("Unsupported conversion profile")
    for name in ("name","platform","input_extension","output_extension","tool_sha256","provenance"):
        if not isinstance(value[name],str):raise ValueError("Invalid conversion profile text")
    if (not 1<=len(value["name"].strip())<=100 or not 10<=len(value["provenance"].strip())<=2000
            or value["input_extension"] not in COMPATIBLE.get(value["platform"],set())
            or value["output_extension"]!=".cia" or not HEX.fullmatch(value["tool_sha256"])):
        raise ValueError("Profile must identify an approved 3DS/GBA to CIA tool, exact digest and compatibility")
    args=value["arguments"]
    if (type(args) is not list or not 2<=len(args)<=32 or args.count("{input}")!=1 or args.count("{output}")!=1 or
            any(not isinstance(a,str) or (a not in ("{input}","{output}") and
                (not _LITERAL.fullmatch(a) or a in (".","..") or ".." in a)) for a in args)):
        raise ValueError("Use fixed flags and exactly one input/output placeholder; no paths or shell expressions")
    if (type(value["max_output_bytes"]) is not int or not 1<=value["max_output_bytes"]<=2**40 or
            type(value["timeout_seconds"]) is not int or not 1<=value["timeout_seconds"]<=86400):
        raise ValueError("Invalid reviewed conversion limits")
    return ConversionProfile(**{k:tuple(v) if k=="arguments" else v for k,v in value.items() if k!="format"})


def load_profile(path):
    path=_check_path(path,file=True)
    if path.stat().st_size>32768:raise ValueError("Conversion profile too large")
    return parse_profile(json.loads(path.read_text(encoding="utf-8-sig")))


def _profile(profile):
    if type(profile) is not ConversionProfile:raise ValueError("Exact conversion profile required")
    data=asdict(profile);data["arguments"]=list(data["arguments"]);data["format"]=1
    if parse_profile(data)!=profile:raise ValueError("Conversion profile changed")
    return data


def eligible(session,profile):
    _profile(profile)
    return tuple(r for r in session.digital.list_verified() if r["origin"]=="application"
        and r["platform"]==profile.platform and r["file_path"] and
        Path(r["file_path"]).suffix.casefold()==profile.input_extension and
        type(r["size_bytes"]) is int and r["size_bytes"]>0 and HEX.fullmatch(r["sha256"] or ""))


def _tool(session,profile):
    matches=[(r,p) for r,p,status,_,unknown in list_managed(session.layout)
             if r["category"]=="Conversion utility" and r["sha256"]==profile.tool_sha256
             and p.suffix.casefold()==".exe" and status=="Stored (recheck before use)" and not unknown]
    if len(matches)!=1:raise ValueError("Discover and retain exactly one matching approved standalone converter executable")
    return matches[0]


@dataclass(frozen=True)
class ConversionReview:
    profile:ConversionProfile
    version_id:str
    record:tuple
    source:object
    tool:object
    target:object
    filename:str
    expected_sha256:str|None


def review(session,profile,version_id,destination,filename,*,expected_sha256=None,_check_capacity=True):
    _profile(profile)
    if not _safe_name(filename) or Path(filename).suffix.casefold()!=profile.output_extension:
        raise ValueError("Choose an ordinary new CIA filename")
    if expected_sha256 is not None and (not isinstance(expected_sha256,str) or not HEX.fullmatch(expected_sha256)):
        raise ValueError("Expected output SHA-256 must be independently known")
    row=next((r for r in eligible(session,profile) if r["version_id"]==version_id),None)
    if row is None:raise ValueError("Select an eligible application-verified archive")
    _,tool=_tool(session,profile)
    source=exact_file(row["file_path"]);executable=exact_file(tool)
    if source.size_bytes!=row["size_bytes"]:raise ValueError("Archive size changed")
    folder=_external(session,destination)
    if session.destination is not None and (folder==session.destination or session.destination in folder.parents):
        raise ValueError("Select a separate derived output folder, not acquisition storage")
    target,free=inspect_folder(folder)
    if (folder/filename).exists() or (folder/filename).is_symlink():
        raise FileExistsError("Converted output already exists; no overwrite")
    if _check_capacity and free<source.size_bytes+2*profile.max_output_bytes:
        raise ValueError("Insufficient space for reviewed input, temporary and final output")
    with closing(session.digital._connect()) as db:
        if session.digital._manifest_table(db) and db.execute("SELECT 1 FROM digital_file_manifests WHERE version_id=?",(version_id,)).fetchone():
            raise ValueError("Select a single-file archive")
        _check_overlap(db,folder/filename,set())
    return ConversionReview(profile,version_id,tuple(sorted(row.items())),source,executable,target,filename,expected_sha256)


def _remove_copy(candidate,digest):
    # Exact owned staging bytes only; use the proven exclusive native disposal
    # primitive and never delete the original library file or final result.
    from .legacy_cleanup import _exclusive_partial
    with _exclusive_partial(candidate) as (actual,check,delete):
        if actual!=digest:raise ValueError("Changed work file retained")
        check();delete()


def convert(session,plan,*,confirmed=False,cancelled=None,progress=None):
    if confirmed is not True:raise PermissionError("Approve the exact trusted executable, flags and conversion")
    if type(plan) is not ConversionReview:raise ValueError("Exact reviewed conversion required")
    profile=plan.profile
    def fresh(check_capacity=True):
        return review(session,profile,plan.version_id,plan.target.path,plan.filename,expected_sha256=plan.expected_sha256,_check_capacity=check_capacity)
    def status(message):
        if progress:progress(message)
    with session.archive_review_operation():
        if fresh()!=plan:raise ValueError("Converted game, tool or destination changed since review")
        root=Path(plan.target.path)
        job=root/("GAM-Conversion-"+uuid4().hex)
        with _folder_guard(root,plan.target) as (_,_,_,parent_check):
            job.mkdir()
            parent_check()
        work,_=inspect_folder(job)
        profile_data=_profile(profile)
        source_digest=dict(plan.record)["sha256"]
        _write_marker(job/"intent.json",canonical(dict(format=1,profile=profile_data,
            version_id=plan.version_id,source_sha256=source_digest,filename=plan.filename,expected_sha256=plan.expected_sha256)))
        try:
            with verified_file(plan.source,cancelled=cancelled) as (digest,source_check):
                if digest!=source_digest:raise ValueError("Original archive hash differs from registration")
                with verified_file(plan.tool,cancelled=cancelled) as (tool_digest,tool_check):
                    if tool_digest!=profile.tool_sha256:raise ValueError("Managed converter digest changed")
                    status("Copying and verifying original into isolated working folder...")
                    input_name="input"+profile.input_extension
                    output_name="result"+profile.output_extension
                    with copied_file(plan.source,work,input_name,source_digest,confirmed=True,cancelled=cancelled) as (copied,check):
                        check()
                    output=job/output_name
                    args=[str(job/input_name) if a=="{input}" else str(output) if a=="{output}" else a for a in profile.arguments]
                    status("Running approved converter; original remains read-only...")
                    # Reopen the staged source with read-only sharing so even
                    # a converter that attempts in-place editing fails closed.
                    with verified_file(copied,cancelled=cancelled) as (input_digest,input_check):
                        if input_digest!=source_digest:raise ValueError("Staged input changed")
                        with _folder_guard(job,work) as (_,_,_,work_check):
                            run_job([plan.tool.observed_path,*args],job,job/"converter.log",timeout=profile.timeout_seconds,
                                max_output=profile.max_output_bytes,output=output,cancelled=cancelled)
                            work_check()
                        input_check()
                    source_check();tool_check()
                    if inspect_folder(job)[0]!=work:raise ValueError("Conversion working folder changed")
                    result=exact_file(output,expected_volume=work.volume_id)
                    if not 0<result.size_bytes<=profile.max_output_bytes:raise ValueError("Converted output size outside reviewed limits")
                    status("Verifying derived output before publishing...")
                    with verified_file(result,cancelled=cancelled) as (actual,output_check):
                        if plan.expected_sha256 and actual!=plan.expected_sha256:
                            raise ValueError("Converted output differs from expected digest")
                        if fresh(False)!=plan:raise ValueError("Conversion review changed during execution")
                        with copied_file(result,plan.target,plan.filename,actual,confirmed=True,cancelled=cancelled) as (final,final_check):
                            source_check();tool_check();output_check();final_check()
                            _write_marker(job/"complete.json",canonical(dict(format=1,output=final.observed_path,
                                size=final.size_bytes,sha256=actual,independently_verified=plan.expected_sha256 is not None)))
            # Publish succeeded. Only known work files can be discarded;
            # unknown files/logs and receipts remain for troubleshooting.
            cleanup=[]
            for candidate,digest in ((copied,source_digest),(result,actual)):
                try:_remove_copy(candidate,digest)
                except (OSError,ValueError) as exc:cleanup.append(str(exc))
            return final.observed_path,actual,plan.expected_sha256 is not None,str(job),tuple(cleanup)
        except Exception as exc:
            raise ValueError(f"{exc}; working evidence retained at {job}") from exc
