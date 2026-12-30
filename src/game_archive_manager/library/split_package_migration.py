"""Complete, receipt-bound split package migration; never move individual members."""
import json
from pathlib import Path
from .archive_manifest import validate_manifest
from .archive_path_evidence import _canonical_path
from .verified_copy import exact_file
from .pipeline_archive import _safe_name
from .drive_identity import ArchiveLocation
from .package_acquisition import _member_plan, _validate_members


def split_receipt(job):
    """Match every registered member to the immutable full extraction manifest."""
    if job.state!="complete" or "package" not in job.request:
        raise ValueError("Package acquisition is not complete")
    record=job.receipts["extract"]
    extraction=record["extraction"]
    if (not _safe_name(extraction["name"]) or extraction["download"]!=job.receipts["download"]):
        raise ValueError("Package extract receipt differs")
    evidence=extraction["evidence"]
    validate_manifest(evidence)
    valid,missing=_member_plan(job,Path(extraction["name"]),evidence)
    expected=[dict(version_id=m.version_id,path=m.path,size=size,sha256=digest) for m,_,size,digest in valid]
    if (missing or record["registration"]!={"package_id":job.request["package"]["id"],"members":expected}
            or len({m["version_id"] for m in expected})!=len(expected)
            or job.version_id not in {m["version_id"] for m in expected}
            or len({m["path"] for m in expected})<2):
        raise ValueError("Missing or conflicting split package receipt")
    return evidence,{m["version_id"]:m for m in expected}


def package_root(paths,members,name):
    if set(paths)!=set(members):raise ValueError("Package member coverage differs")
    roots=set()
    for vid,raw in paths.items():
        if _canonical_path(raw)!=raw:raise ValueError("Invalid package member path")
        path=Path(raw)
        parts=tuple(members[vid]["path"].split("/"))
        if tuple(path.parts[-len(parts):])!=parts or len(path.parents)<len(parts):
            raise ValueError("Package member path differs from receipt")
        root=path.parents[len(parts)-1]
        if root.name!=name:raise ValueError("Package root name differs from receipt")
        roots.add(root)
    if len(roots)!=1:raise ValueError("Package members do not share an exact root")
    return roots.pop()


def validate_bindings(members,bindings,root,package_id):
    """Check native registry receipt and one-to-one physical outputs."""
    if set(bindings)!=set(members):raise ValueError("Incomplete package bindings")
    volumes=set(); identities={}; paths={}
    for vid,m in members.items():
        row=bindings[vid]
        path=root.joinpath(*m["path"].split("/"))
        ArchiveLocation(row["volume_id"],row["relative_path"])
        if (row["relative_path"]!=str(path)[3:] or
                (row["size_bytes"],row["sha256"],row["package_id"])!=(m["size"],m["sha256"],package_id)):
            raise ValueError("Saved package location differs from receipt")
        volumes.add(row["volume_id"])
        key=(row["volume_id"],row["file_id"])
        if identities.setdefault(key,m["path"])!=m["path"] or paths.setdefault(m["path"],key)!=key:
            raise ValueError("Ambiguous physical package member identities")
    if len(volumes)!=1:raise ValueError("Package locations span multiple volumes")


def split_item(session,db,jobs,job,by_version,source,locations,manifests):
    from .archive_migration import MigrationItem,_job_members,_check_overlap
    # A shared output follows the existing single-file flow.
    raw=job.receipts.get("extract",{}).get("registration",{}).get("members",[])
    if len({m["path"] for m in raw})<2:return None
    evidence,members=split_receipt(job)
    _validate_members(db,job)
    ids=set(members)
    if [j.job_id for j in jobs if ids & _job_members(j)]!=[job.job_id]:
        raise ValueError("Overlapping package operations")
    rows=[by_version[vid] for vid in sorted(ids)]
    root=package_root({r["version_id"]:r["file_path"] for r in rows},members,
                      job.receipts["extract"]["extraction"]["name"])
    if source not in root.parents:return None
    _check_overlap(db,root,ids)
    bindings={}
    saved=[]
    for r in rows:
        vid=r["version_id"];m=members[vid]
        if (r["size_bytes"],r["sha256"])!=(m["size"],m["sha256"]):
            raise ValueError("Package digital record differs from receipt")
        if manifests and db.execute("SELECT 1 FROM digital_file_manifests WHERE version_id=?",(vid,)).fetchone():
            raise ValueError("Unexpected member manifest")
        row=db.execute("SELECT * FROM existing_archive_locations WHERE version_id=?",(vid,)).fetchone() if locations else None
        if row is not None:bindings[vid]=dict(row)
        saved.append(tuple(row or ()))
    pid=job.request["package"]["id"]
    if bindings:validate_bindings(members,bindings,root,pid)
    versions=tuple((r["version_id"],r["title"],r["platform"],r["edition"],r["game_id"],
                    r["verified_at"],r["archived_at"],r["hash_matched"]) for r in rows)
    return MigrationItem(str(root),evidence["size"],evidence["sha256"],versions,pid,job.job_id,tuple(saved),
                         manifest_json=json.dumps(evidence,sort_keys=True),
                         member_paths=tuple(members[v[0]]["path"] for v in versions))


def check_native_sources(item,volume,observed=None):
    for name,saved in zip(item.member_paths,item.location_records):
        if not saved:continue
        candidate=observed[name] if observed is not None else exact_file(Path(item.path).joinpath(*name.split("/")),expected_volume=volume)
        if (candidate.location.volume_id,candidate.location.relative_path,candidate.file_id)!=(saved[1],saved[2],saved[3]):
            raise ValueError("Recorded package physical identity changed")

def recheck_split(session,reviewed,original,*,cancelled=None,progress=None):
    """Rebind every package member together after resolving the remembered volume."""
    from contextlib import closing
    from .existing_archive import remembered,resolve_recorded_path
    from .archive_migration import canonical_migration_registered,_check_overlap,_job_members
    from .manifest_migration import guarded_manifest
    pid=reviewed["package_id"]
    group={row["version_id"]:row for row in original if row["package_id"]==pid}
    jobs=[j for j in session.pipeline.jobs() if set(group)&_job_members(j)]
    if len(jobs)!=1 or not canonical_migration_registered(session.digital,jobs[0]):
        raise ValueError("Complete migrated package evidence required")
    job=jobs[0]
    evidence,members=split_receipt(job)
    if set(group)!=set(members):raise ValueError("Incomplete saved package members")
    paths={vid:resolve_recorded_path(ArchiveLocation(row["volume_id"],row["relative_path"]))[0]
           for vid,row in group.items()}
    root=package_root(paths,members,job.receipts["extract"]["extraction"]["name"])
    validate_bindings(members,group,root,pid)
    observed={}
    with guarded_manifest(root,evidence,expected_volume=reviewed["volume_id"],
                          cancelled=cancelled,progress=progress,member_locations=observed) as (_,recheck):
        with closing(session.digital._connect()) as db:
            with db:
                db.execute("BEGIN IMMEDIATE")
                actual={row["version_id"]:dict(row) for row in db.execute(
                    "SELECT l.*,d.file_path,g.title,v.platform FROM existing_archive_locations l "
                    "JOIN digital_records d ON d.version_id=l.version_id JOIN game_versions v ON v.id=l.version_id "
                    "JOIN games g ON g.id=v.game_id WHERE l.package_id=?",(pid,))}
                if actual!=group or job not in session.pipeline.jobs():
                    raise ValueError("Saved package state changed during recheck")
                _validate_members(db,job)
                _check_overlap(db,root,set(group))
                recheck()
                for vid,row in group.items():
                    m=members[vid];candidate=observed[m["path"]]
                    if (candidate.location.volume_id,candidate.location.relative_path,candidate.file_id,candidate.size_bytes)!=(
                            row["volume_id"],row["relative_path"],row["file_id"],row["size_bytes"]):
                        raise ValueError("Remembered package member physical identity changed")
                    existing=db.execute("SELECT * FROM digital_records WHERE version_id=?",(vid,)).fetchone()
                    if existing is None or (existing["origin"],existing["size_bytes"],existing["sha256"])!=(
                            "application",m["size"],m["sha256"]):
                        raise ValueError("Package digital record differs from receipt")
                    if any(r[0] not in group for r in db.execute("SELECT version_id FROM existing_archive_locations WHERE volume_id=? AND (file_id=? OR relative_path=? COLLATE NOCASE)",(candidate.location.volume_id,candidate.file_id,candidate.location.relative_path))):
                        raise ValueError("Package member identity belongs to another archive")
                    db.execute("UPDATE existing_archive_locations SET modified_token=? WHERE version_id=?",(candidate.modified_token,vid))
                    db.execute("UPDATE digital_records SET file_path=? WHERE version_id=?",(candidate.observed_path,vid))
                    db.execute("INSERT INTO digital_events(version_id,origin,recorded_at,file_path,size_bytes,sha256,hash_matched) VALUES (?,'application',?,?,?,?,?)",
                               (vid,session.digital._now(),candidate.observed_path,m["size"],m["sha256"],existing["hash_matched"]))
                recheck()
    return paths[reviewed["version_id"]],len(group)
