"""Current authorized catalog correction exchange. No new sources or library edits."""
import csv
import io
import json
import tempfile
import zipfile
from collections import Counter
from dataclasses import asdict
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from .acquisition_session import AuthorizedRelease
from .application_profiles import profile_document, save_application_profile
from .local_artwork_cache import _versions
from .pipeline_archive import _check_path

FIELDS = ("snapshot_id","library_version_id","source_id","source_search_override","confidence","needs_review","evidence")
MAX_CSV = 8*1024*1024


def _digest(value):
    return sha256(json.dumps(value,sort_keys=True,ensure_ascii=True,separators=(",",":")).encode()).hexdigest()


def _safe_cell(value):
    # Prevent spreadsheet formula execution for source/library-controlled text.
    text = "" if value is None else str(value)
    return "'" + text if text.lstrip().startswith(("=","+","-","@")) or text.startswith(("\t","\r","\n")) else text


def _csv(fields, rows):
    out=io.StringIO(newline="")
    writer=csv.DictWriter(out,fieldnames=fields)
    writer.writeheader()
    for row in rows:
        writer.writerow({key:_safe_cell(row.get(key)) for key in fields})
    return out.getvalue().encode("utf-8-sig")


def snapshot(session, platform):
    if session.profile_restart_required or session.pipeline.worker_state()!="stopped":
        raise ValueError("Stop acquisition and apply saved settings before reviewing corrections")
    profile,digest=profile_document(session.layout)
    if profile is None:
        raise ValueError("Configure an authorized source catalog first")
    entries=tuple(AuthorizedRelease(**{"version_id":"",**item}) for item in profile["releases"])
    if set(entries)!=set(session.catalog.values())|set(session.releases.values()):
        raise ValueError("Authorized catalog changed; restart GAM")
    jobs=session.pipeline.jobs()
    occupied_ids={job.version_id for job in jobs}
    occupied_urls={job.request.get("url") for job in jobs}
    versions=_versions(session.adapter.load())
    identities={session._identity(version) for version in versions.values()}
    missing={}
    for row,release in session.prepare(platform):
        v=row.version
        if release is None and v.version_id not in occupied_ids:
            missing[v.version_id]=dict(library_game_id=v.game_id,library_version_id=v.version_id,
                original_title=v.title,platform=v.platform,edition=v.edition or "",
                attempted_search=v.title,failure_reason="No exact authorized release match")
    candidates={}
    url_counts=Counter(entry.url for entry in entries)
    for index,entry in enumerate(entries):
        if entry.platform!=platform:
            continue
        source_id=_digest(asdict(entry))
        available=(not entry.version_id and (entry.title,entry.platform,entry.edition) not in identities
            and entry.url not in occupied_urls and url_counts[entry.url]==1)
        candidates[source_id]=(index,entry,available)
    token=_digest([digest,platform,missing,[(key,available) for key,(_,_,available) in candidates.items()]])
    return profile,digest,token,missing,candidates


def export_bundle(session,platform,parent):
    profile,digest,token,missing,candidates=snapshot(session,platform)
    if not missing:
        raise ValueError("No unmatched pending versions to export")
    folder=Path(tempfile.mkdtemp(prefix="GAM-source-corrections-",dir=_check_path(parent)))
    missing_fields=("library_game_id","library_version_id","original_title","platform","edition","attempted_search","failure_reason")
    source_fields=("source_id","listing_title","platform","edition","source_host","expected_download_bytes","available")
    files={
        "Unmatched_Games.csv":_csv(missing_fields,missing.values()),
        "Authorized_Catalog.csv":_csv(source_fields,(
            dict(source_id=key,listing_title=entry.title,platform=entry.platform,edition=entry.edition,
                 source_host=urlsplit(entry.url).hostname,expected_download_bytes=entry.expected_download_bytes,
                 available="yes" if available else "no") for key,(_,entry,available) in candidates.items())),
        "Vimms_Match_Corrections.csv":_csv(FIELDS,(
            dict(snapshot_id=token,library_version_id=key,needs_review="yes") for key in missing)),
        "README_ChatGPT_Instructions.md":(
            "# GAM source match corrections\n"
            "Use Unmatched_Games.csv and Authorized_Catalog.csv only. This is a current permitted catalog snapshot, not proof of a live Vimm crawl.\n"
            "Return Vimms_Match_Corrections.csv with exactly the template header and the original snapshot/version IDs. "
            "Match only the same platform and edition to an available=yes source_id, retaining its exact listing title in source_search_override. "
            "Never invent IDs, URLs, listings, package coverage or change a library title/platform. "
            "Use confidence=high and needs_review=no only for a confidently supported standalone mapping; include evidence explaining the match. "
            "If uncertain or a compilation may cover multiple games, leave needs_review=yes; these rows are not applied. "
            "A source may be assigned only once. GAM presents proposed changes for owner approval and revalidates the current snapshot before saving.\n"
        ).encode("utf8")}
    for name,content in files.items():
        with (folder/name).open("xb") as out:
            out.write(content)
    with zipfile.ZipFile(folder/"GAM_Source_Corrections.zip","x",compression=zipfile.ZIP_DEFLATED) as archive:
        for name in files:
            archive.write(folder/name,name)
    return folder


def read_corrections(path):
    p=_check_path(path,file=True)
    with p.open("rb") as stream:
        data=stream.read(MAX_CSV+1)
    if len(data)>MAX_CSV:
        raise ValueError("Correction CSV exceeds size limit")
    reader=csv.DictReader(io.StringIO(data.decode("utf-8-sig"),newline=""),strict=True)
    if tuple(reader.fieldnames or ())!=FIELDS:
        raise ValueError("Unexpected correction CSV header")
    rows=list(reader)
    if any(None in row or None in row.values() for row in rows):
        raise ValueError("Malformed correction CSV row")
    return rows


def plan_corrections(session,platform,rows):
    profile,digest,token,missing,candidates=snapshot(session,platform)
    proposed=[]
    seen_versions=set()
    seen_sources=set()
    for row in rows:
        if set(row)!=set(FIELDS) or row["snapshot_id"]!=token:
            raise ValueError("Correction snapshot is stale; export a fresh bundle")
        vid=row["library_version_id"]
        if vid not in missing or vid in seen_versions:
            raise ValueError("Unknown, duplicate or no longer unmatched version")
        seen_versions.add(vid)
        if row["needs_review"].strip().lower()=="yes":
            continue
        if row["needs_review"].strip().lower()!="no" or row["confidence"].strip().lower()!="high" or not row["evidence"].strip():
            raise ValueError("Only evidenced high-confidence corrections may be proposed")
        if vid in session.releases:
            raise ValueError("Version already has a source binding; repair the stale source profile first")
        key=row["source_id"]
        if key not in candidates or key in seen_sources:
            raise ValueError("Unknown or duplicate listing ID")
        index,entry,available=candidates[key]
        v=missing[vid]
        if not available or entry.platform!=v["platform"] or entry.edition!=v["edition"] or row["source_search_override"] not in (entry.title,_safe_cell(entry.title)):
            raise ValueError("Listing is reserved or does not exactly match reviewed platform, edition and source name")
        seen_sources.add(key)
        proposed.append((vid,index,entry.title,v["original_title"],key,row["evidence"]))
    return digest,token,tuple(proposed)


def apply_corrections(session,platform,rows,reviewed):
    current=plan_corrections(session,platform,rows)
    if current!=reviewed or not current[2]:
        raise ValueError("No approved current corrections")
    profile,digest=profile_document(session.layout)
    if digest!=current[0]:
        raise ValueError("Source profile changed")
    for vid,index,listing,title,key,evidence in current[2]:
        entry=profile["releases"][index]
        if _digest(asdict(AuthorizedRelease(**{"version_id":"",**entry})))!=key:
            raise ValueError("Source evidence changed")
        profile["releases"][index]={**entry,"version_id":vid,"title":title,"source_search_override":listing}
    save_application_profile(session.layout,profile,digest)
    session.profile_restart_required=True
    return len(current[2])
