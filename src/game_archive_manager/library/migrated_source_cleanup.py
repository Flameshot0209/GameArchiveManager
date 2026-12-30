"""Optional, separately approved deletion of exact originals retained by migration.
Receipts are committed with archive relocation. Deletion never follows history
guesses and keeps verified destination files leased until the operation ends.
"""
from contextlib import closing,contextmanager,ExitStack
from dataclasses import asdict,dataclass
from pathlib import Path
from uuid import uuid4
import json
import re

from .archive_path_evidence import LocatedArchiveEvidence
from .drive_identity import ArchiveLocation
from .existing_archive import verified_file,_table
from .archive_migration import _external,_check_overlap
from .verified_copy import exact_file,inspect_folder,_folder_guard
from .manifest_migration import guarded_manifest
from .legacy_cleanup import _exclusive_partial

TABLE="migration_retained_sources"


def _schema(db,create=False):
    row=db.execute("SELECT type FROM sqlite_master WHERE name=?",(TABLE,)).fetchone()
    if row is None:
        if not create:return False
        db.execute("CREATE TABLE migration_retained_sources (receipt_id TEXT PRIMARY KEY, receipt_json TEXT NOT NULL, removed_json TEXT NOT NULL)")
    elif row[0]!="table":raise ValueError("Invalid migration receipt store")
    fields=[(r[1],r[2],r[3],r[5]) for r in db.execute("PRAGMA table_info(migration_retained_sources)")]
    if fields!=[("receipt_id","TEXT",0,1),("receipt_json","TEXT",1,0),("removed_json","TEXT",1,0)]:
        raise ValueError("Invalid migration receipt schema")
    return True


def _binding(db,vid):
    row=db.execute("SELECT d.version_id,d.file_path,d.origin,d.size_bytes,d.sha256,l.volume_id,l.relative_path,"
        "l.file_id,l.modified_token,l.package_id FROM digital_records d JOIN existing_archive_locations l ON d.version_id=l.version_id WHERE d.version_id=?",(vid,)).fetchone()
    if row is None or row[2]!="application":raise ValueError("Live migrated registration missing")
    return list(row)


def _encoded(data):
    return json.dumps(data,sort_keys=True,separators=(",",":"),ensure_ascii=True)


def record_migration(db,item,source_root,target_root,source_members,target_members,source_file,target_file):
    """Called solely in the verified relocation transaction while leases are held."""
    manifest=json.loads(item.manifest_json) if item.manifest_json else None
    if manifest:
        rows=manifest["members"]
        if set(source_members)!=set(target_members) or set(source_members)!={r["path"] for r in rows}:
            raise ValueError("Incomplete migrated member evidence")
        pairs=[dict(source=asdict(source_members[r["path"]]),target=asdict(target_members[r["path"]]),sha256=r["sha256"],name=r["path"]) for r in rows]
    else:
        pairs=[dict(source=asdict(source_file),target=asdict(target_file),sha256=item.sha256,name=item.name)]
    bindings=[_binding(db,vid[0]) for vid in item.versions]
    value=dict(format=1,source_root=source_root,target_root=target_root,manifest=manifest,
        target_identity=asdict(target_file),bindings=bindings,pairs=pairs)
    _schema(db,True)
    db.execute("INSERT INTO migration_retained_sources VALUES (?,?,?)",(uuid4().hex,_encoded(value),"[]"))


def _decode_file(raw):
    if type(raw) is not dict or set(raw)!={"location","observed_path","file_id","size_bytes","modified_token"}:
        raise ValueError("Invalid exact migration evidence")
    loc=ArchiveLocation(**raw["location"])
    from .archive_path_evidence import _canonical_path
    path=raw["observed_path"]
    if (_canonical_path(path)!=path or path[3:]!=loc.relative_path or type(raw["size_bytes"]) is not int
            or raw["size_bytes"]<0 or not raw["file_id"] or not raw["modified_token"]):
        raise ValueError("Invalid exact migration identity")
    return LocatedArchiveEvidence(loc,path,raw["file_id"],raw["size_bytes"],raw["modified_token"])


def _row(db,receipt_id):
    if not isinstance(receipt_id,str) or not re.fullmatch("[0-9a-f]{32}",receipt_id) or not _schema(db):
        raise ValueError("Unknown retained-source receipt")
    row=db.execute("SELECT receipt_json,removed_json FROM migration_retained_sources WHERE receipt_id=?",(receipt_id,)).fetchone()
    if row is None:raise ValueError("Unknown retained-source receipt")
    data=json.loads(row[0]);removed=json.loads(row[1])
    if (type(data) is not dict or set(data)!={"format","source_root","target_root","manifest","target_identity","bindings","pairs"}
            or data["format"]!=1 or type(data["pairs"]) is not list or not data["pairs"]
            or type(removed) is not list or any(type(i) is not int or not 0<=i<len(data["pairs"]) for i in removed)
            or len(set(removed))!=len(removed)):
        raise ValueError("Invalid migration receipt")
    return data,set(removed)


def receipts(session):
    with closing(session.digital._connect()) as db:
        if not _schema(db):return ()
        result=[]
        for row in db.execute("SELECT receipt_id FROM migration_retained_sources ORDER BY rowid DESC"):
            data,removed=_row(db,row[0])
            if len(removed)<len(data["pairs"]):
                result.append((row[0],data["source_root"],data["target_root"],len(data["pairs"])-len(removed)))
        return tuple(result)


def _validate_live(session,db,data):
    if not _table(db):raise ValueError("Migrated archive identity registry missing")
    if not data["bindings"] or len({b[0] for b in data["bindings"]})!=len(data["bindings"]):
        raise ValueError("Invalid migration bindings")
    for binding in data["bindings"]:
        if _binding(db,binding[0])!=binding:
            raise ValueError("Library registration changed after migration; original retained")
    # Source must not overlap *any* currently registered path, including paths
    # claimed by another migration or newly registered archive.
    old=Path(data["source_root"]);new=Path(data["target_root"])
    _external(session,old.parent);_external(session,new.parent)
    if old==new or old in new.parents or new in old.parents:
        raise ValueError("Migration source/destination overlap")
    _check_overlap(db,old,set())
    for pair in data["pairs"]:
        src=_decode_file(pair["source"])
        if db.execute("SELECT 1 FROM existing_archive_locations WHERE volume_id=? AND (file_id=? OR relative_path=? COLLATE NOCASE)",
            (src.location.volume_id,src.file_id,src.location.relative_path)).fetchone():
            raise ValueError("Original is still registered; retained")
    target=_decode_file(data["target_identity"])
    if target.observed_path!=str(new):raise ValueError("Destination receipt differs")
    manifest=data["manifest"]
    if manifest is None:
        if len(data["pairs"])!=1:raise ValueError("Invalid single-file migration receipt")
        pair=data["pairs"][0];src=_decode_file(pair["source"]);dst=_decode_file(pair["target"])
        if src.observed_path!=str(old) or dst!=target:raise ValueError("Single-file migration path differs")
        if any(b[1]!=str(new) or b[3]!=dst.size_bytes or b[4]!=pair["sha256"] or b[5:9]!=[dst.location.volume_id,dst.location.relative_path,dst.file_id,dst.modified_token] for b in data["bindings"]):
            raise ValueError("Single-file migration binding differs")
    else:
        from .archive_manifest import validate_manifest
        _,members=validate_manifest(manifest)
        if len(members)!=len(data["pairs"]):raise ValueError("Manifest coverage differs")
        byname={row["path"]:row for row in members}
        seen=set()
        for pair in data["pairs"]:
            name=pair["name"];row=byname[name];src=_decode_file(pair["source"]);dst=_decode_file(pair["target"])
            if (name in seen or src.observed_path!=str(old.joinpath(*name.split("/"))) or dst.observed_path!=str(new.joinpath(*name.split("/")))
                    or src.size_bytes!=row["size"] or dst.size_bytes!=row["size"] or pair["sha256"]!=row["sha256"]):
                raise ValueError("Manifest member receipt differs")
            seen.add(name)
        for b in data["bindings"]:
            if b[1]==str(new):
                if (b[3],b[4],b[5:9])!=(manifest["size"],manifest["sha256"],[target.location.volume_id,target.location.relative_path,target.file_id,target.modified_token]):
                    raise ValueError("Directory binding differs")
                row=db.execute("SELECT manifest_json FROM digital_file_manifests WHERE version_id=?",(b[0],)).fetchone()
                if row is None or json.loads(row[0])!=manifest:raise ValueError("Live folder manifest changed")
            else:
                matches=[pair for pair in data["pairs"] if pair["target"]["observed_path"]==b[1]]
                if len(matches)!=1:raise ValueError("Split member binding differs")
                pair=matches[0];dst=_decode_file(pair["target"])
                if (b[3],b[4],b[5:9])!=(dst.size_bytes,pair["sha256"],[dst.location.volume_id,dst.location.relative_path,dst.file_id,dst.modified_token]):
                    raise ValueError("Split member identity differs")
    return target


@contextmanager
def _destination(data,target,cancelled):
    if data["manifest"]:
        members={}
        with guarded_manifest(target.observed_path,data["manifest"],expected_volume=target.location.volume_id,
                expected_file_id=target.file_id,cancelled=cancelled,member_locations=members) as (actual,check):
            if actual!=target or any(members[pair["name"]]!=_decode_file(pair["target"]) for pair in data["pairs"]):
                raise ValueError("Destination evidence changed; originals retained")
            yield check
    else:
        with verified_file(target,cancelled=cancelled,allow_empty=True) as (digest,check):
            if digest!=data["pairs"][0]["sha256"]:raise ValueError("Destination hash differs; original retained")
            yield check


def _source(pair,cancelled):
    src=_decode_file(pair["source"]);path=Path(src.observed_path)
    if not re.fullmatch("[0-9a-f]{64}",pair["sha256"]):raise ValueError("Invalid retained digest")
    # Distinguish an absent selected file from an absent drive or missing parent.
    folder,_=inspect_folder(path.parent)
    if folder.volume_id!=src.location.volume_id:raise ValueError("Original volume changed")
    try:path.lstat()
    except FileNotFoundError:return None
    if exact_file(path,expected_volume=src.location.volume_id)!=src:
        raise ValueError("Original identity changed; retained")
    with verified_file(src,cancelled=cancelled,allow_empty=True) as (digest,check):
        if digest!=pair["sha256"]:raise ValueError("Original bytes changed; retained")
        check()
    return src


@dataclass(frozen=True)
class CleanupReview:
    receipt_id:str
    data_json:str
    removed:tuple
    present:tuple
    absent:tuple


def review(session,receipt_id,*,cancelled=None,progress=None):
    with session.archive_review_operation(),closing(session.digital._connect()) as db:
        data,removed=_row(db,receipt_id);target=_validate_live(session,db,data)
        present=[];absent=[]
        with _destination(data,target,cancelled) as check:
            for i,pair in enumerate(data["pairs"]):
                if i in removed:continue
                if progress:progress("Reviewing "+pair["name"])
                src=_source(pair,cancelled)
                if src is None:absent.append(i)
                else:present.append(i)
            check()
        return CleanupReview(receipt_id,_encoded(data),tuple(sorted(removed)),tuple(present),tuple(absent))


def cleanup(session,plan,*,confirmed=False,cancelled=None,progress=None):
    if confirmed is not True:raise PermissionError("Separately approve permanent removal of reviewed originals")
    if type(plan) is not CleanupReview:raise ValueError("Exact cleanup review required")
    deleted=[]
    with session.archive_review_operation(),closing(session.digital._connect()) as db:
        data,removed=_row(db,plan.receipt_id);target=_validate_live(session,db,data)
        if _encoded(data)!=plan.data_json or tuple(sorted(removed))!=plan.removed:
            raise ValueError("Migration receipt changed; review again")
        with _destination(data,target,cancelled) as check:
            # Preflight every source before deleting even one. Already absent
            # files are reported as absent, not as successfully deleted by GAM.
            present=[];absent=[]
            for i,pair in enumerate(data["pairs"]):
                if i in removed:continue
                src=_source(pair,cancelled)
                if src is None:absent.append(i)
                else:present.append(i)
            if tuple(present)!=plan.present or tuple(absent)!=plan.absent:
                raise ValueError("Original presence changed; review again")
            for i in present:
                if cancelled and cancelled():raise ValueError("Cleanup cancelled; completed removals recorded")
                pair=data["pairs"][i];src=_decode_file(pair["source"])
                if progress:progress("Removing reviewed original: "+pair["name"])
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    current,done=_row(db,plan.receipt_id)
                    if current!=data or done!=removed:raise ValueError("Migration receipt changed")
                    _validate_live(session,db,data);check()
                    with _exclusive_partial(src,cancelled=cancelled) as (digest,original_check,delete):
                        if digest!=pair["sha256"]:raise ValueError("Original bytes changed; retained")
                        original_check();check();delete()
                    try:Path(src.observed_path).lstat()
                    except FileNotFoundError:pass
                    else:raise ValueError("Original path is still present after removal; inspect before retry")
                    removed.add(i)
                    db.execute("UPDATE migration_retained_sources SET removed_json=? WHERE receipt_id=?",(_encoded(sorted(removed)),plan.receipt_id))
                deleted.append(src.observed_path)
        return tuple(deleted),tuple(_decode_file(data["pairs"][i]["source"]).observed_path for i in absent)
