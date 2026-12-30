"""Explicit shared package acquisition, exact member evidence and atomic registration."""
from contextlib import closing
from dataclasses import dataclass, asdict
from pathlib import Path
import re
from .archive_manifest import _safe_relative
from .pipeline_archive import _check_path, _verify, _verify_output, _read


@dataclass(frozen=True)
class PackageMember:
    version_id: str
    title: str
    platform: str
    edition: str
    path: str
    sha256: str

    def __post_init__(self):
        if (not all(isinstance(v,str) and v.strip() for v in (self.version_id,self.title,self.platform,self.path))
                or not isinstance(self.edition,str) or not _safe_relative(self.path)
                or not isinstance(self.sha256,str) or not re.fullmatch("[0-9a-fA-F]{64}",self.sha256)):
            raise ValueError("Package members require exact identity, safe output path and independent SHA-256")
        object.__setattr__(self,"sha256",self.sha256.lower())


def normalize_package(release):
    raw=release.package_members
    if not isinstance(raw,(tuple,list)):
        raise ValueError("Package members must be an explicit list")
    members=tuple(m if type(m) is PackageMember else PackageMember(**m) for m in raw)
    if not members:
        if release.package_id != "" or release.package_name != "":
            raise ValueError("Package identity requires explicit members")
        return ()
    if (not isinstance(release.package_id,str) or not release.package_id.strip()
            or not isinstance(release.package_name,str) or not release.package_name.strip()
            or not release.expected_zip_sha256 or not 2<=len(members)<=512
            or len({m.version_id for m in members})!=len(members)
            or any(m.platform!=release.platform for m in members)):
        raise ValueError("Package requires the exact library identity, all members and authorized archive digest")
    members=tuple(sorted(members,key=lambda m:m.version_id))
    leader=members[0]
    if (release.version_id,release.title,release.platform,release.edition)!=(leader.version_id,leader.title,leader.platform,leader.edition):
        raise ValueError("Package leader must be the first stable member ID")
    paths={}
    for m in members:
        prior=paths.setdefault(m.path.casefold(),(m.path,m.sha256))
        if prior!=(m.path,m.sha256):
            raise ValueError("Conflicting evidence for shared package output")
    return members


def validate_release_groups(entries):
    from collections import Counter
    packages=[entry for entry in entries if entry.package_members]
    ids=[m.version_id for entry in packages for m in entry.package_members]
    explicit={entry.version_id for entry in entries if entry.version_id}
    urls=Counter(entry.url for entry in entries)
    if (len(set(ids))!=len(ids)
            or any(m.version_id in explicit and m.version_id!=entry.version_id for entry in packages for m in entry.package_members)
            or any(urls[entry.url]!=1 for entry in packages)):
        raise ValueError("Overlapping package releases or duplicate package source")


def package_request(release):
    return {"id":release.package_id,"name":release.package_name,"members":[asdict(m) for m in release.package_members]}


def matches_snapshot(release,snapshot,*,require_pending=False):
    if not release.package_members:
        return False
    package=next((p for p in snapshot.library.catalog.packages if p.package_id==release.package_id),None)
    if (package is None or package.title!=release.package_name or package.platform!=release.platform
            or set(package.member_version_ids)!={m.version_id for m in release.package_members}):
        return False
    rows={r.version.version_id:r for r in snapshot.rows}
    allowed={"package_review_required"} if require_pending else {"package_review_required","historical_verified_application"}
    for m in release.package_members:
        row=rows.get(m.version_id)
        if (row is None or row.status not in allowed or row.package_ids!=(release.package_id,)
                or (row.version.title,row.version.platform,row.version.edition or "")!=(m.title,m.platform,m.edition)):
            return False
    return True


def _member_plan(job,path,evidence):
    package=job.request["package"]
    members=tuple(PackageMember(**m) for m in package["members"])
    if evidence.get("kind")=="manifest":
        files={m["path"]:(path.joinpath(*m["path"].split("/")),m["size"],m["sha256"]) for m in evidence["members"]}
    else:
        files={path.name:(path,evidence["size"],evidence["sha256"])}
    valid=[];missing=[]
    for member in members:
        item=files.get(member.path)
        if item is None or item[1]<=0 or item[2]!=member.sha256:
            missing.append(member.title)
        else:
            valid.append((member,*item))
    return valid,missing


def _validate_members(db,job):
    package=job.request["package"]
    expected=tuple(PackageMember(**m) for m in package["members"])
    pkg=db.execute("SELECT package_name,platform FROM archive_packages WHERE id=?",(package["id"],)).fetchone()
    if pkg is None or tuple(pkg)!=(package["name"],job.request["platform"]):
        raise ValueError("Package identity changed")
    actual=db.execute("SELECT v.id,g.title,v.platform,COALESCE(v.edition,''),v.is_preferred "
        "FROM archive_package_members m JOIN game_versions v ON v.id=m.version_id JOIN games g ON g.id=v.game_id "
        "WHERE m.package_id=? ORDER BY v.id",(package["id"],)).fetchall()
    if [tuple(r) for r in actual]!=[(m.version_id,m.title,m.platform,m.edition,1) for m in expected]:
        raise ValueError("Package membership, title or preferred version changed")
    for member in expected:
        memberships=db.execute("SELECT package_id FROM archive_package_members WHERE version_id=?",(member.version_id,)).fetchall()
        if [r[0] for r in memberships]!=[package["id"]]:
            raise ValueError("Overlapping package membership requires review")
    return expected


def register_package(digital,job,path,evidence,*,relocate=False,expected_registration=None):
    """Commit independently verified members atomically, never overwrite unrelated data.

    If some expected members are absent or mismatched, persist only valid ones.
    Raise after commit so the owned ZIP remains and the job requires review.
    """
    path=_check_path(path)
    _verify_output(path,evidence)
    valid,missing=_member_plan(job,path,evidence)
    results=[{"version_id":m.version_id,"path":m.path,"size":size,"sha256":digest}
             for m,_,size,digest in valid]
    registration={"package_id":job.request["package"]["id"],"members":results}
    if relocate and (missing or expected_registration!=registration):
        raise ValueError("Relocated package differs from complete registration receipt")
    # Check each distinct output again before the transaction. Same compilation
    # path is hashed once regardless of how many logical members it fulfills.
    for output,size,digest in {(p,size,digest) for _,p,size,digest in valid}:
        _verify(output,{"size":size,"sha256":digest})
    with closing(digital._connect()) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            _validate_members(db,job)
            # Preflight every member before changing any records.
            current={}
            for m in job.request["package"]["members"]:
                vid=m["version_id"]
                row=db.execute("SELECT * FROM digital_records WHERE version_id=?",(vid,)).fetchone()
                if row is not None:
                    current[vid]=row
            valid_ids={m.version_id for m,_,_,_ in valid}
            if set(current)-valid_ids:
                raise ValueError("Package contains previously registered but unverified member evidence")
            for m,output,size,digest in valid:
                row=current.get(m.version_id)
                if digital._manifest_table(db) and db.execute("SELECT 1 FROM digital_file_manifests WHERE version_id=?",(m.version_id,)).fetchone():
                    raise ValueError("Package cannot replace an existing directory registration")
                if row is not None:
                    if row["origin"]!="application" or row["size_bytes"]!=size or row["sha256"]!=digest:
                        raise ValueError("Package cannot replace existing archive evidence")
                    if row["file_path"]!=str(output):
                        if not relocate:
                            raise ValueError("Package cannot replace existing archive path")
                        old=Path(row["file_path"])
                        relative=output.relative_to(path.parent)
                        if (tuple(old.parts[-len(relative.parts):])!=relative.parts
                                or len(old.parts)<=len(relative.parts)
                                or old.parts[-len(relative.parts)-1]!=job.job_id):
                            raise ValueError("Prior package path is not bound to the same job and output")
                elif relocate:
                    raise ValueError("Relocation cannot create a missing package registration")
            now=digital._now()
            for m,output,size,digest in valid:
                row=current.get(m.version_id)
                if row is not None and row["file_path"]==str(output):
                    continue
                if row is None:
                    db.execute("INSERT INTO digital_records(version_id,origin,file_path,size_bytes,sha256,verified_at,hash_matched) "
                               "VALUES (?,'application',?,?,?,?,NULL)",(m.version_id,str(output),size,digest,now))
                else:
                    db.execute("UPDATE digital_records SET file_path=? WHERE version_id=?",(str(output),m.version_id))
                db.execute("INSERT INTO digital_events(version_id,origin,recorded_at,file_path,size_bytes,sha256,hash_matched) "
                           "VALUES (?,'application',?,?,?,?,NULL)",(m.version_id,now,str(output),size,digest))
    if missing:
        raise ValueError("Package members missing or digest mismatch; ZIP retained: "+", ".join(missing))
    return registration


def reconcile_package(digital,job,destination):
    record=job.receipts["extract"]
    folder=_check_path(destination/job.job_id)
    if (_read(folder/".gam-owner.json")!={"job_id":job.job_id,"role":"extract"}
            or _read(folder/".gam-register.json")!=record or _read(folder/".gam-extract.json")!=record["extraction"]
            or record["extraction"]["download"]!=job.receipts["download"]):
        raise ValueError("Relocated package receipts changed")
    from .pipeline_archive import _safe_name
    receipt=record["extraction"]
    if not _safe_name(receipt["name"]):
        raise ValueError("Unsafe package output name")
    return register_package(digital,job,folder/receipt["name"],receipt["evidence"],
                            relocate=True,expected_registration=record["registration"])



def package_progress(jobs):
    """One shared pipeline status for every associated version, no disk access."""
    result={}
    for job in jobs:
        package=job.request.get("package")
        if not package or job.state=="complete":
            continue
        if job.state=="failed":
            label="Package needs review"
        elif job.state=="pending":
            label={"download":"Package queued","extract":"Package downloaded","artwork":"Package artwork queued"}[job.stage]
        else:
            label={"download":"Package downloading","extract":"Package extracting","artwork":"Package artwork"}[job.stage]
            if job.stage in ("download","extract") and job.bytes_total:
                label+=f" {min(99,int(100*job.bytes_done/job.bytes_total))}%"
        for member in package["members"]:
            result[member["version_id"]]=label
    return result
