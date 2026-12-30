"""Explicit per-physical-file archive migration with retained originals.

A verified canonical registration is changed only in one SQLite transaction
after both source and no-overwrite destination have been checked. Complete
single-output acquisition receipts remain historical; their current volume
mapping takes precedence over the original output location. Directory manifests and complete split-output packages preserve their exact tree.
"""
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import re
import json

from .existing_archive import _table
from .verified_copy import copied_file, exact_file, inspect_folder
from .pipeline_archive import _check_path, _safe_name
from .archive_path_evidence import _canonical_path
from .drive_identity import ArchiveLocation


@dataclass(frozen=True)
class MigrationItem:
    path: str
    size: int
    sha256: str
    versions: tuple
    package_id: str | None
    job_id: str | None
    location_records: tuple
    reason: str = ""
    manifest_json: str | None = None
    member_paths: tuple = ()

    @property
    def name(self):
        return Path(self.path).name

    @property
    def titles(self):
        return ", ".join(row[1] + " (" + row[2] + ")" for row in self.versions)


def _job_members(job):
    return {job.version_id} | {row["version_id"] for row in job.request.get("package", {}).get("members", [])}


def _receipt(job):
    """Return exact registered member/size/hash mapping for single output."""
    if job.state != "complete":
        raise ValueError("Acquisition job must finish before migration")
    if not isinstance(job.receipts.get("extract"), dict):
        raise ValueError("Completed job lacks extraction evidence")
    registration = job.receipts["extract"]["registration"]
    evidence = job.receipts["extract"]["extraction"]["evidence"]
    if "package" in job.request:
        rows = registration["members"]
        if (registration["package_id"] != job.request["package"]["id"]
                or len(rows) != len(_job_members(job))):
            raise ValueError("Incomplete package receipt")
        if len({(m["path"], m["size"], m["sha256"]) for m in rows}) != 1:
            from .split_package_migration import split_receipt
            split_receipt(job)
        mapping = {m["version_id"]: (m["size"], m["sha256"]) for m in rows}
        if set(mapping) != _job_members(job):
            raise ValueError("Incomplete package receipt")
        return mapping
    mapping = {registration["version_id"]: (registration["size"], registration["sha256"])}
    if mapping != {job.version_id: (evidence["size"], evidence["sha256"])}:
        raise ValueError("Registration differs from extraction receipt")
    return mapping


def canonical_migration_registered(digital, job):
    """Completed job evidence remains historical after verified migration.

    The native registry is checked against the complete immutable receipt.
    Never undo a migration simply because the old job destination still exists.
    """
    with closing(digital._connect()) as db:
        if not _table(db):
            return False
        ids = _job_members(job)
        rows = [db.execute("SELECT l.*,d.file_path,d.origin,d.size_bytes AS registered_size,"
                           "d.sha256 AS registered_sha FROM existing_archive_locations l "
                           "JOIN digital_records d ON d.version_id=l.version_id WHERE l.version_id=?",
                           (vid,)).fetchone() for vid in sorted(ids)]
        if not any(row is not None for row in rows):
            return False
        if any(row is None for row in rows):
            raise ValueError("Incomplete migrated job location evidence; no automatic rebind")
        mapping = _receipt(job)
        evidence=job.receipts["extract"]["extraction"]["evidence"]
        if evidence.get("kind")=="manifest" and "package" not in job.request:
            if not digital._manifest_table(db):raise ValueError("Migrated directory manifest missing")
            manifest=db.execute("SELECT manifest_json,manifest_sha256 FROM digital_file_manifests WHERE version_id=?",(job.version_id,)).fetchone()
            if manifest is None or json.loads(manifest[0])!=evidence or manifest[1]!=evidence["sha256"]:
                raise ValueError("Migrated directory manifest differs from acquisition receipt")
            if rows[0]["modified_token"]!="manifest:"+evidence["sha256"]:
                raise ValueError("Migrated directory identity evidence missing")
        package_id = job.request.get("package", {}).get("id")
        distinct = "package" in job.request and len({m["path"] for m in job.receipts["extract"]["registration"]["members"]}) > 1
        if distinct:
            from .split_package_migration import split_receipt, package_root, validate_bindings
            from .package_acquisition import _validate_members
            _validate_members(db,job)
            _, members = split_receipt(job)
            root = package_root({row["version_id"]:row["file_path"] for row in rows}, members,
                                job.receipts["extract"]["extraction"]["name"])
            validate_bindings(members, {row["version_id"]:dict(row) for row in rows}, root, package_id)
        elif len({(row["volume_id"],row["file_id"],row["relative_path"]) for row in rows}) != 1:
            raise ValueError("Conflicting migrated job locations")
        for row in rows:
            ArchiveLocation(row["volume_id"], row["relative_path"])
            if (row["origin"] != "application" or row["package_id"] != package_id
                    or row["reason"].split("\\n",1)[0] != "Verified archive migration"
                    or (row["size_bytes"],row["sha256"]) != mapping[row["version_id"]]
                    or (row["registered_size"],row["registered_sha"]) != mapping[row["version_id"]]
                    or _canonical_path(row["file_path"])[3:] != row["relative_path"]):
                raise ValueError("Migrated registration differs from completed job receipt")
        return True


def _items(session, db, jobs, source_folder):
    rows = db.execute("SELECT d.*,g.title,v.platform,v.edition,v.game_id FROM digital_records d "
                      "JOIN game_versions v ON v.id=d.version_id JOIN games g ON g.id=v.game_id "
                      "WHERE d.origin='application' ORDER BY d.version_id").fetchall()
    grouped = {}
    for row in rows:
        if not row["file_path"]:
            continue
        path = Path(row["file_path"])
        if source_folder not in path.parents:
            continue
        grouped.setdefault(str(path).casefold(), []).append(dict(row))
    locations = _table(db)
    manifests = session.digital._manifest_table(db)
    packages = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='archive_package_members'").fetchone()
    items = []
    consumed=set()
    from .split_package_migration import split_item
    by_version={r["version_id"]:dict(r) for r in rows}
    for job in jobs:
        if "package" not in job.request or not _job_members(job).issubset(by_version):
            continue
        try:
            item=split_item(session,db,jobs,job,by_version,source_folder,locations,manifests)
        except (KeyError,TypeError,ValueError):
            # Keep every original ineligible per-path row visible for review.
            continue
        if item is not None:
            items.append(item)
            consumed.update(r[0] for r in item.versions)
    for group in grouped.values():
        if all(r["version_id"] in consumed for r in group):
            continue
        first = group[0]
        path, size, digest = (first[k] for k in ("file_path","size_bytes","sha256"))
        ids = {r["version_id"] for r in group}
        versions = tuple((r["version_id"],r["title"],r["platform"],r["edition"],r["game_id"],
                          r["verified_at"],r["archived_at"],r["hash_matched"]) for r in group)
        saved = tuple(tuple(db.execute("SELECT * FROM existing_archive_locations WHERE version_id=?",(r["version_id"],)).fetchone() or ()) if locations else () for r in group)
        package_id = job_id = None
        reason = ""
        manifest_json=None
        try:
            if (_canonical_path(path) != path or not _safe_name(Path(path).name)
                    or type(size) is not int or size <= 0 or not re.fullmatch("[0-9a-f]{64}",digest or "")
                    or any((r["file_path"],r["size_bytes"],r["sha256"]) != (path,size,digest) for r in group)):
                raise ValueError("Conflicting or unsupported recorded file evidence")
            manifest_rows=[db.execute("SELECT manifest_json,manifest_sha256 FROM digital_file_manifests WHERE version_id=?",(vid,)).fetchone() for vid in ids] if manifests else []
            if any(manifest_rows):
                if len(ids)!=1 or not all(manifest_rows):raise ValueError("Ambiguous directory manifest registration")
                manifest_json,manifest_sha=manifest_rows[0]
                from .archive_manifest import validate_manifest
                evidence=json.loads(manifest_json);validate_manifest(evidence)
                if (evidence["size"],evidence["sha256"],manifest_sha)!=(size,digest,digest):
                    raise ValueError("Directory manifest differs from digital record")
            memberships = set()
            if packages:
                for vid in ids:
                    memberships.update(row[0] for row in db.execute("SELECT package_id FROM archive_package_members WHERE version_id=?",(vid,)))
            if len(memberships) > 1:
                raise ValueError("Ambiguous package membership")
            if memberships:
                package_id = next(iter(memberships))
                if {r[0] for r in db.execute("SELECT version_id FROM archive_package_members WHERE package_id=?",(package_id,))} != ids:
                    raise ValueError("Package has separate outputs; migrate as complete package")
            elif len(ids)>1:
                raise ValueError("Unrelated versions share a path; review association first")
            related = [job for job in jobs if ids & _job_members(job)]
            if related:
                if len(related)!=1 or _job_members(related[0])!=ids:
                    raise ValueError("Archive shares a queued or split package operation")
                job=related[0]
                if _receipt(job)!={vid:(size,digest) for vid in ids}:
                    raise ValueError("Acquisition receipt does not match archive")
                if job.request.get("package",{}).get("id")!=package_id:
                    raise ValueError("Acquisition package identity differs")
                if manifest_json is not None and job.receipts["extract"]["extraction"]["evidence"]!=json.loads(manifest_json):
                    raise ValueError("Directory manifest differs from acquisition receipt")
                job_id=job.job_id
            if any(saved):
                if not all(saved) or len({(row[1],row[2],row[3]) for row in saved})!=1:
                    raise ValueError("Conflicting saved file identities")
                if any((r[4],r[5],r[7])!=(size,digest,package_id) for r in saved):
                    raise ValueError("Saved location differs from record")
                if manifest_json is not None and saved[0][6]!="manifest:"+digest:
                    raise ValueError("Saved directory identity differs from manifest")
        except (KeyError, TypeError, ValueError) as exc:
            reason = str(exc)
        items.append(MigrationItem(path,size,digest,versions,package_id,job_id,saved,reason,manifest_json))
    return tuple(sorted(items,key=lambda item:(item.titles.casefold(),item.path.casefold())))


def _external(session, folder):
    from ..core.application_layout import ApplicationLayout
    if ApplicationLayout._open(session.layout.root,session.layout.mode,create=False)!=session.layout:
        raise ValueError("Application layout changed")
    folder=_check_path(folder)
    forbidden=[session.layout.root]
    if session.external_staging is not None:forbidden.append(session.external_staging)
    if any(folder==p or folder in p.parents or p in folder.parents for p in forbidden):
        raise ValueError("Choose an archive folder separate from application data and staging")
    return folder


def preview(session, source_folder, destination_folder):
    source=_external(session,source_folder)
    destination=_external(session,destination_folder)
    if source==destination or source in destination.parents or destination in source.parents:
        raise ValueError("Choose separate, nonnested source and destination folders")
    if session.destination is not None and (destination==session.destination or session.destination in destination.parents):
        raise ValueError("Migration destination cannot be inside active acquisition output")
    source_evidence,_=inspect_folder(source)
    target,free=inspect_folder(destination)
    with closing(session.digital._connect()) as db:
        db.execute("BEGIN")
        items = _items(session,db,session.pipeline.jobs(),source)
    return source_evidence,target,free,items


def _check_overlap(db,target,ids):
    path=Path(target)
    for row in db.execute("SELECT version_id,file_path FROM digital_records WHERE file_path IS NOT NULL"):
        other=Path(row[1])
        if row[0] not in ids and (path==other or path in other.parents or other in path.parents):
            raise ValueError("Destination overlaps another registered archive")


def migrate(session, source_folder, target_folder, item, *, confirmed=False, retry=False,
            cancelled=None, progress=None):
    if confirmed is not True:
        raise PermissionError("Review and approve copying and updating the library path")
    if type(item) is not MigrationItem or item.reason:
        raise ValueError("Select an eligible reviewed archive")
    source=_external(session,source_folder.path)
    destination=_external(session,target_folder.path)
    if (source==destination or source in destination.parents or destination in source.parents
            or source not in Path(item.path).parents):
        raise ValueError("Source and destination scope differ from review")
    if session.destination is not None and (destination==session.destination or session.destination in destination.parents):
        raise ValueError("Migration destination cannot be inside active acquisition output")
    with session.archive_review_operation():
        if inspect_folder(source)[0]!=source_folder:
            raise ValueError("Selected source folder changed")
        with closing(session.digital._connect()) as db:
            db.execute("BEGIN")
            if item not in _items(session,db,session.pipeline.jobs(),source):
                raise ValueError("Archive mapping changed since review")
            _check_overlap(db,destination/item.name,{r[0] for r in item.versions})
            if item.member_paths:
                _check_overlap(db,item.path,{r[0] for r in item.versions})
        member_outputs={}
        member_sources={}
        candidate=None
        if item.manifest_json is not None:
            from .manifest_migration import copied_manifest
            source_id=item.location_records[0][3] if any(item.location_records) and not item.member_paths else None
            if not item.member_paths and any(item.location_records) and (item.location_records[0][1],item.location_records[0][2])!=(source_folder.volume_id,item.path[3:]):
                raise ValueError("Recorded directory location differs; recheck original")
            if item.member_paths:
                from .split_package_migration import check_native_sources
                check_native_sources(item,source_folder.volume_id)
            operation=copied_manifest(item.path,target_folder,item.name,json.loads(item.manifest_json),
                confirmed=True,retry=retry,expected_source_volume=source_folder.volume_id,
                expected_source_id=source_id,cancelled=cancelled,progress=progress,
                source_members=member_sources,target_members=member_outputs)
        else:
            candidate=exact_file(item.path,expected_volume=source_folder.volume_id)
            if candidate.size_bytes!=item.size:
                raise ValueError("Recorded source size differs")
            if any(item.location_records):
                row=item.location_records[0]
                if (candidate.location.volume_id,candidate.location.relative_path,candidate.file_id)!=(row[1],row[2],row[3]):
                    raise ValueError("Recorded physical identity differs; recheck original location")
            operation=copied_file(candidate,target_folder,item.name,item.sha256,confirmed=True,
                         reuse_matching=retry,cancelled=cancelled,progress=progress)
        with operation as (output,recheck):
            with closing(session.digital._connect()) as db:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    if item not in _items(session,db,session.pipeline.jobs(),source):
                        raise ValueError("Archive mapping changed during copy; verified destination retained")
                    _table(db,create=True)
                    ids={r[0] for r in item.versions}
                    _check_overlap(db,output.observed_path,ids)
                    if any(row[0] not in ids for row in db.execute("SELECT version_id FROM digital_records WHERE file_path=? COLLATE NOCASE",(output.observed_path,))):
                        raise ValueError("Destination already belongs to another archive")
                    if any(row[0] not in ids for row in db.execute("SELECT version_id FROM existing_archive_locations WHERE volume_id=? AND (file_id=? OR relative_path=? COLLATE NOCASE)",(output.location.volume_id,output.file_id,output.location.relative_path))):
                        raise ValueError("Destination physical identity already belongs to another archive")
                    if inspect_folder(source)[0]!=source_folder:
                        raise ValueError("Source folder changed during copy")
                    recheck()
                    if item.member_paths:
                        from .split_package_migration import check_native_sources
                        _check_overlap(db,item.path,ids)
                        check_native_sources(item,source_folder.volume_id,member_sources)
                    evidence_by_path={m["path"]:m for m in json.loads(item.manifest_json)["members"]} if item.member_paths else {}
                    for i,(version,saved) in enumerate(zip(item.versions,item.location_records)):
                        vid=version[0]
                        if item.member_paths:
                            member=item.member_paths[i]
                            current=member_outputs[member]
                            size,digest=evidence_by_path[member]["size"],evidence_by_path[member]["sha256"]
                        else:
                            current=output
                            size,digest=item.size,item.sha256
                        if any(row[0] not in ids for row in db.execute("SELECT version_id FROM existing_archive_locations WHERE volume_id=? AND (file_id=? OR relative_path=? COLLATE NOCASE)",(current.location.volume_id,current.file_id,current.location.relative_path))):
                            raise ValueError("Destination member physical identity already belongs to another archive")
                        reason="Verified archive migration\\nFrom: "+item.path
                        if saved:
                            reason+="\\nPrior provenance: "+saved[8][:2000]
                        db.execute("INSERT INTO existing_archive_locations VALUES (?,?,?,?,?,?,?,?,?,?) ON CONFLICT(version_id) DO UPDATE SET volume_id=excluded.volume_id,relative_path=excluded.relative_path,file_id=excluded.file_id,size_bytes=excluded.size_bytes,sha256=excluded.sha256,modified_token=excluded.modified_token,package_id=excluded.package_id,reason=excluded.reason,expected_sha256=excluded.expected_sha256",
                            (vid,current.location.volume_id,current.location.relative_path,current.file_id,size,digest,current.modified_token,item.package_id,reason,saved[9] if saved else None))
                        db.execute("UPDATE digital_records SET file_path=? WHERE version_id=?",(current.observed_path,vid))
                        db.execute("INSERT INTO digital_events(version_id,origin,recorded_at,file_path,size_bytes,sha256,hash_matched) VALUES (?,'application',?,?,?,?,?)",
                                   (vid,session.digital._now(),current.observed_path,size,digest,version[7]))
                    recheck()
                    from .migrated_source_cleanup import record_migration
                    record_migration(db,item,item.path,output.observed_path,member_sources,member_outputs,candidate,output)
                    recheck()
        return output.observed_path
