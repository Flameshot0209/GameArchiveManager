"""Explicit live archive discovery and no-overwrite association of existing bytes."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
import ctypes as ct
from ctypes import wintypes as wt
import re
from time import monotonic

from .archive_inventory import InventoryScope
from .archive_match_catalog import read_match_catalog
from .archive_association_review import ArchiveReviewSession
from .archive_path_evidence import ExactPathAuthorization, LocatedArchiveEvidence, validate_archive_path
from .drive_identity import ArchiveLocation, VolumeObservation, VolumeSnapshot, reconcile_volumes, normalize_drive_root, normalize_volume_id
from .windows_volume_provider import _Win32VolumeApi
from .windows_path_metadata import _NativeHandleApi, _GuardedPathProvider, _INVALID, _FLAGS, _SHARE_READ, _OPEN_EXISTING
from .windows_archive_inventory import inventory_windows_archives
from .pipeline_archive import _check_path

EXTENSIONS=(".iso",".chd",".cso",".rvz",".wbfs",".gcm",".gba",".nds",".3ds",".cci",".cia",".nsp",".xci",".pbp")
MAX_FILE=2**50


def selected_volume(path, *, expected=None, api=None):
    """Complete mount evidence for the one explicitly selected volume only."""
    api=api or _Win32VolumeApi()
    root=normalize_drive_root(str(Path(path).anchor))
    volume=normalize_volume_id(api.root_volume_name(root))
    if expected is not None and expected!=volume:
        raise ValueError("Drive letter belongs to another volume")
    guid="\\\\?\\Volume{"+volume+"}\\"
    roots=[]
    for mount in api.mount_paths(guid):
        try:
            letter=normalize_drive_root(mount)
        except ValueError:
            continue
        if normalize_volume_id(api.root_volume_name(letter))!=volume:
            raise ValueError("Volume mount changed")
        roots.append(letter)
    if roots!=[root] or normalize_volume_id(api.root_volume_name(root))!=volume:
        raise ValueError("Selected volume must have one unambiguous drive letter")
    return reconcile_volumes((),VolumeSnapshot((VolumeObservation(volume,(root,)),),True))


@dataclass(frozen=True)
class Discovery:
    inventory: object
    catalog: object
    review: object | None


def discover(session, directory, platform, *, confirmed=False, cancelled=None):
    if confirmed is not True:
        raise PermissionError("Explicit folder inventory approval required")
    from ..core.application_layout import ApplicationLayout
    if ApplicationLayout._open(session.layout.root,session.layout.mode,create=False)!=session.layout:
        raise ValueError("Application layout changed")
    folder=_check_path(directory)
    if not folder.is_dir() or not folder.relative_to(folder.anchor).parts:
        raise ValueError("Choose an existing archive folder, not an entire drive")
    forbidden=[session.layout.root]
    if session.external_staging is not None:
        forbidden.append(session.external_staging)
    if any(folder==root or folder in root.parents or root in folder.parents for root in forbidden):
        raise ValueError("Archive discovery cannot scan application or download-staging folders")
    view=selected_volume(folder)
    loc=view.locate_path(str(folder))
    scope=InventoryScope(str(folder),loc.volume_id,EXTENSIONS,max_entries=20000,max_candidates=5000)
    inventory=inventory_windows_archives(view,scope,native_inventory_authorized=True,cancelled=cancelled)
    catalog=read_match_catalog(session.layout.library_database())
    review=ArchiveReviewSession(inventory,catalog,platform=platform) if inventory.reviewable else None
    return Discovery(inventory,catalog,review)


class _ReadApi(_NativeHandleApi):
    def __init__(self):
        super().__init__()
        kernel=ct.WinDLL("kernel32",use_last_error=True)
        self._read_bytes=_Win32VolumeApi._bind(kernel,"ReadFile",wt.BOOL,wt.HANDLE,ct.c_void_p,wt.DWORD,ct.POINTER(wt.DWORD),ct.c_void_p)

    def open_read(self,path):
        handle=self._open(path,0x80000080,_SHARE_READ,None,_OPEN_EXISTING,_FLAGS,None)
        if handle in (None,0,_INVALID):
            raise self._error("CreateFileW archive read")
        return handle

    def chunks(self,handle):
        buffer=ct.create_string_buffer(1024*1024)
        count=wt.DWORD()
        while True:
            if not self._read_bytes(handle,buffer,len(buffer),ct.byref(count),None):
                raise self._error("ReadFile archive")
            if not count.value:
                break
            yield buffer.raw[:count.value]


@contextmanager
def verified_file(candidate, *, cancelled=None, progress=None, consume=None, allow_empty=False):
    """Hash the exact no-follow native handle; retain ancestors/read lease until commit."""
    if type(candidate) is not LocatedArchiveEvidence or not (0 if allow_empty is True else 1)<=candidate.size_bytes<=MAX_FILE:
        raise ValueError("Invalid or empty archive evidence")
    path=candidate.observed_path
    _check_path(path,file=True)  # ambiguous hardlinks are not associated automatically
    view=selected_volume(path,expected=candidate.location.volume_id)
    api=_ReadApi()
    mode=api.begin()
    guard=_GuardedPathProvider(api,path,candidate.location.volume_id)
    handle=None
    try:
        actual=validate_archive_path(view,path,expected_location=candidate.location,
            authorization=ExactPathAuthorization((path,)),provider=guard)
        if actual!=candidate:
            raise ValueError("File changed since the review; rescan")
        guid="\\\\?\\Volume{"+candidate.location.volume_id+"}\\"+candidate.location.relative_path
        handle=api.open_read(guid)
        expected=guard.inspect_component(path)
        if api.metadata(handle,candidate.location.volume_id,candidate.location.relative_path)!=expected:
            raise ValueError("Read handle does not match reviewed file")
        digest=sha256();count=0;last=monotonic()
        for chunk in api.chunks(handle):
            if cancelled and cancelled():
                raise ValueError("Verification cancelled; nothing registered")
            count+=len(chunk)
            if count>candidate.size_bytes:
                raise ValueError("File grew during verification")
            digest.update(chunk)
            if consume is not None:
                consume(chunk)
            if progress and (count==candidate.size_bytes or monotonic()-last>=.5):
                progress(count,candidate.size_bytes)
                last=monotonic()
        def recheck():
            if (count!=candidate.size_bytes or guard.inspect_component(path)!=expected
                    or api.metadata(handle,candidate.location.volume_id,candidate.location.relative_path)!=expected
                    or api.root_volume_id(path[:3])!=candidate.location.volume_id):
                raise ValueError("File or volume changed during verification")
            if cancelled and cancelled():
                raise ValueError("Verification cancelled; nothing registered")
            _check_path(path,file=True)
        recheck()
        yield digest.hexdigest(),recheck
    finally:
        try:
            if handle is not None: api.close_component(handle)
        finally:
            try: guard.close()
            finally: api.end(mode)


def _table(db,create=False):
    row=db.execute("SELECT type FROM sqlite_master WHERE name='existing_archive_locations' COLLATE NOCASE").fetchone()
    if row is None and not create:
        return False
    if row is None:
        db.execute("""CREATE TABLE existing_archive_locations (
            version_id TEXT PRIMARY KEY REFERENCES digital_records(version_id) ON DELETE CASCADE,
            volume_id TEXT NOT NULL, relative_path TEXT NOT NULL, file_id TEXT NOT NULL,
            size_bytes INTEGER NOT NULL, sha256 TEXT NOT NULL, modified_token TEXT NOT NULL,
            package_id TEXT, reason TEXT NOT NULL, expected_sha256 TEXT)""")
    elif row[0]!="table":
        raise ValueError("Invalid archive location registry")
    fields=[(r[1],r[2],r[3],r[5]) for r in db.execute("PRAGMA table_info(existing_archive_locations)")]
    expected=[("version_id","TEXT",0,1)]+[(x,t,1,0) for x,t in (
        ("volume_id","TEXT"),("relative_path","TEXT"),("file_id","TEXT"),("size_bytes","INTEGER"),
        ("sha256","TEXT"),("modified_token","TEXT"))]+[("package_id","TEXT",0,0),("reason","TEXT",1,0),("expected_sha256","TEXT",0,0)]
    foreign=[(r[2],r[3],r[4],r[6]) for r in db.execute("PRAGMA foreign_key_list(existing_archive_locations)")]
    if fields!=expected or foreign!=[("digital_records","version_id","version_id","CASCADE")]:
        raise ValueError("Unexpected archive location registry schema")
    return True


def remembered(digital):
    with closing(digital._connect()) as db:
        if not _table(db): return ()
        return tuple(dict(row) for row in db.execute(
            "SELECT l.*,d.file_path,g.title,v.platform FROM existing_archive_locations l "
            "JOIN digital_records d ON d.version_id=l.version_id JOIN game_versions v ON v.id=l.version_id "
            "JOIN games g ON g.id=v.game_id ORDER BY g.title,l.version_id"))


def _target_members(session,target,candidate,expected):
    catalog=read_match_catalog(session.layout.library_database()).catalog
    if target.kind=="version":
        rows=[v for v in catalog.versions if v.version_id==target.target_id]
        if len(rows)!=1 or (rows[0].title,rows[0].platform,rows[0].game_id,rows[0].edition)!=(target.title,target.platform,target.game_id,target.edition):
            raise ValueError("Selected library identity changed")
        if any(target.target_id in p.member_version_ids for p in catalog.packages):
            raise ValueError("Package member requires confirmed package output coverage")
        return rows,None,expected
    if target.kind!="package":
        raise ValueError("Unknown association target")
    if session.profile_restart_required:
        raise ValueError("Restart to apply the saved package source profile")
    package=next((p for p in catalog.packages if p.package_id==target.target_id),None)
    if not package or (package.title,package.platform,package.member_version_ids)!=(target.title,target.platform,target.member_version_ids):
        raise ValueError("Package membership changed")
    release=next((r for r in session.package_releases if r.package_id==package.package_id),None)
    if (not release or release.package_name!=package.title or release.platform!=package.platform
            or set(package.member_version_ids)!={m.version_id for m in release.package_members}
            or len({(m.path,m.sha256) for m in release.package_members})!=1):
        raise ValueError("Shared compilation association requires an independently verified package catalog covering every member")
    member=release.package_members[0]
    if expected and expected!=member.sha256:
        raise ValueError("Expected digest conflicts with approved package evidence")
    rows=sorted((v for v in catalog.versions if v.version_id in package.member_version_ids),key=lambda v:v.version_id)
    if [(r.version_id,r.title,r.platform,r.edition) for r in rows]!=[(m.version_id,m.title,m.platform,m.edition) for m in release.package_members]:
        raise ValueError("Package version identities changed")
    return rows,package.package_id,member.sha256


def _commit(session,candidate,target,reason,expected,digest,recheck):
    digital=session.digital
    rows,package_id,expected=_target_members(session,target,candidate,expected)
    if expected and expected!=digest:
        raise ValueError("SHA-256 does not match independently supplied digest")
    ids={r.version_id for r in rows}
    jobs=session.pipeline.jobs()
    if any(ids.intersection({j.version_id}|{m["version_id"] for m in j.request.get("package",{}).get("members",[])}) for j in jobs):
        raise ValueError("Selected version already has an acquisition job; resolve it before linking")
    with closing(digital._connect()) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            from .archive_match_catalog import _read_catalog_transaction
            factory=db.row_factory
            db.row_factory=None
            try:
                fresh,_=_read_catalog_transaction(db)
            finally:
                db.row_factory=factory
            current={v.version_id:v for v in fresh.catalog.versions}
            if any(current.get(r.version_id)!=r for r in rows):
                raise ValueError("Library changed before registration")
            memberships={r.version_id:tuple(p.package_id for p in fresh.catalog.packages if r.version_id in p.member_version_ids) for r in rows}
            if any(value!=((package_id,) if package_id else ()) for value in memberships.values()):
                raise ValueError("Package relationship changed before registration")
            if package_id:
                package=next(p for p in fresh.catalog.packages if p.package_id==package_id)
                if (package.title,package.platform,set(package.member_version_ids))!=(target.title,target.platform,ids):
                    raise ValueError("Package coverage changed before registration")
            _table(db,create=True)
            collision=db.execute("SELECT version_id FROM existing_archive_locations WHERE volume_id=? AND (file_id=? OR relative_path=? COLLATE NOCASE)",
                (candidate.location.volume_id,candidate.file_id,candidate.location.relative_path)).fetchall()
            if any(r[0] not in ids for r in collision):
                raise ValueError("File is already associated with another version")
            collision=db.execute("SELECT version_id FROM digital_records WHERE file_path=? COLLATE NOCASE",(candidate.observed_path,)).fetchall()
            if any(r[0] not in ids for r in collision):
                raise ValueError("Archive path already belongs to another version")
            for version in rows:
                current_record=db.execute("SELECT * FROM digital_records WHERE version_id=?",(version.version_id,)).fetchone()
                location=db.execute("SELECT 1 FROM existing_archive_locations WHERE version_id=?",(version.version_id,)).fetchone()
                if location or (current_record and current_record["origin"]!="imported"):
                    raise ValueError("Existing application verification cannot be replaced")
                if digital._manifest_table(db) and db.execute("SELECT 1 FROM digital_file_manifests WHERE version_id=?",(version.version_id,)).fetchone():
                    raise ValueError("Existing manifest cannot be replaced")
            recheck()
            now=digital._now()
            for version in rows:
                vid=version.version_id
                db.execute("INSERT INTO digital_records(version_id,origin,file_path,size_bytes,sha256,verified_at,hash_matched) VALUES (?,'application',?,?,?,?,?) "
                    "ON CONFLICT(version_id) DO UPDATE SET origin=excluded.origin,file_path=excluded.file_path,size_bytes=excluded.size_bytes,sha256=excluded.sha256,verified_at=excluded.verified_at,hash_matched=excluded.hash_matched",
                    (vid,candidate.observed_path,candidate.size_bytes,digest,now,1 if expected else None))
                db.execute("INSERT INTO digital_events(version_id,origin,recorded_at,file_path,size_bytes,sha256,hash_matched) VALUES (?,'application',?,?,?,?,?)",
                    (vid,now,candidate.observed_path,candidate.size_bytes,digest,1 if expected else None))
                db.execute("INSERT INTO existing_archive_locations VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (vid,candidate.location.volume_id,candidate.location.relative_path,candidate.file_id,candidate.size_bytes,digest,candidate.modified_token,package_id,reason,expected))
            recheck()
    return tuple(sorted(ids))


def associate(session,discovery,candidate,target,*,reason,expected_sha256=None,confirmed=False,cancelled=None,progress=None):
    if confirmed is not True:
        raise PermissionError("Explicit approval of the complete archive and exact target required")
    if (type(discovery) is not Discovery or discovery.review is None or not discovery.inventory.reviewable
            or not any(candidate is item.match.archive for item in discovery.review.items)
            or not any(target is t for t in discovery.review.manual_targets)
                and not any(target is suggestion.target for item in discovery.review.items if candidate is item.match.archive for suggestion in item.match.suggestions)):
        raise ValueError("Select a reviewed exact candidate and same-console target")
    if not isinstance(reason,str) or not reason.strip() or len(reason)>2000:
        raise ValueError("Explicit association reason required")
    if expected_sha256 not in (None,""):
        if not isinstance(expected_sha256,str) or not re.fullmatch("[0-9a-fA-F]{64}",expected_sha256):
            raise ValueError("Expected SHA-256 must be 64 hex characters")
        expected_sha256=expected_sha256.lower()
    else:
        expected_sha256=None
    with session.archive_review_operation():
        _target_members(session,target,candidate,expected_sha256)
        with verified_file(candidate,cancelled=cancelled,progress=progress) as (digest,recheck):
            return _commit(session,candidate,target,reason.strip(),expected_sha256,digest,recheck)



def resolve_recorded_path(location, *, api=None):
    api=api or _Win32VolumeApi()
    guid="\\\\?\\Volume{"+location.volume_id+"}\\"
    roots=[]
    for mount in api.mount_paths(guid):
        try: root=normalize_drive_root(mount)
        except ValueError: continue
        roots.append(root)
    if len(roots)!=1 or normalize_volume_id(api.root_volume_name(roots[0]))!=location.volume_id:
        raise ValueError("Remembered volume is offline or has ambiguous drive letters")
    path=roots[0]+location.relative_path
    return path,selected_volume(path,expected=location.volume_id,api=api)


def recheck_remembered(session,reviewed,*,confirmed=False,cancelled=None,progress=None):
    """Rehash only the remembered physical object; never search other drives."""
    if confirmed is not True:
        raise PermissionError("Explicit saved file recheck required")
    with session.archive_review_operation():
        digital=session.digital
        original=remembered(digital)
        if reviewed not in original:
            raise ValueError("Saved archive evidence changed")
        if reviewed["package_id"] and len({(r["volume_id"],r["file_id"],r["relative_path"]) for r in original
                                           if r["package_id"]==reviewed["package_id"]})>1:
            from .split_package_migration import recheck_split
            return recheck_split(session,reviewed,original,cancelled=cancelled,progress=progress)
        location=ArchiveLocation(reviewed["volume_id"],reviewed["relative_path"])
        group=tuple(row for row in original if row["volume_id"]==location.volume_id and row["file_id"]==reviewed["file_id"])
        if any((r["relative_path"],r["size_bytes"],r["sha256"],r["package_id"])!=
               (location.relative_path,reviewed["size_bytes"],reviewed["sha256"],reviewed["package_id"]) for r in group):
            raise ValueError("Conflicting shared archive evidence")
        path,view=resolve_recorded_path(location)
        from contextlib import contextmanager
        with closing(digital._connect()) as db:
            manifest=db.execute("SELECT manifest_json,manifest_sha256 FROM digital_file_manifests WHERE version_id=?",(reviewed["version_id"],)).fetchone() if digital._manifest_table(db) else None
        if manifest is not None:
            import json
            from .manifest_migration import guarded_manifest
            if manifest[1]!=reviewed["sha256"] or reviewed["modified_token"]!="manifest:"+manifest[1] or len(group)!=1:
                raise ValueError("Saved directory manifest evidence differs")
            evidence=json.loads(manifest[0])
            if (evidence.get("sha256"),evidence.get("size"))!=(manifest[1],reviewed["size_bytes"]):
                raise ValueError("Saved manifest digest or size differs")
            @contextmanager
            def operation():
                with guarded_manifest(path,evidence,expected_volume=location.volume_id,
                                      expected_file_id=reviewed["file_id"],cancelled=cancelled,progress=progress) as (candidate,recheck):
                    yield candidate,manifest[1],recheck
        else:
            from .windows_path_metadata import inspect_windows_archive_path
            @contextmanager
            def operation():
                candidate=inspect_windows_archive_path(view,path,expected_location=location,
                    authorization=ExactPathAuthorization((path,)),native_metadata_authorized=True)
                with verified_file(candidate,cancelled=cancelled,progress=progress) as (digest,recheck):
                    yield candidate,digest,recheck
        with operation() as (candidate,digest,recheck):
            if candidate.file_id!=reviewed["file_id"] or candidate.size_bytes!=reviewed["size_bytes"]:
                raise ValueError("Remembered path no longer contains the same physical archive")
            if digest!=reviewed["sha256"]:
                raise ValueError("Remembered file hash changed; existing historical evidence preserved")
            with closing(digital._connect()) as db:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    _table(db)
                    actual=tuple(dict(row) for row in db.execute(
                        "SELECT l.*,d.file_path,g.title,v.platform FROM existing_archive_locations l "
                        "JOIN digital_records d ON d.version_id=l.version_id JOIN game_versions v ON v.id=l.version_id "
                        "JOIN games g ON g.id=v.game_id WHERE l.volume_id=? AND l.file_id=? ORDER BY g.title,l.version_id",
                        (location.volume_id,reviewed["file_id"])))
                    if actual!=group:
                        raise ValueError("Saved archive evidence changed during recheck")
                    current_manifest=db.execute("SELECT manifest_json,manifest_sha256 FROM digital_file_manifests WHERE version_id=?",(reviewed["version_id"],)).fetchone() if digital._manifest_table(db) else None
                    if current_manifest!=manifest:
                        raise ValueError("Saved archive manifest changed during recheck")
                    ids={r["version_id"] for r in group}
                    if reviewed["package_id"]:
                        memberships={r[0] for r in db.execute("SELECT version_id FROM archive_package_members WHERE package_id=?",(reviewed["package_id"],))}
                        if memberships!=ids:
                            raise ValueError("Saved package coverage changed; manual review required")
                    collisions=db.execute("SELECT version_id FROM digital_records WHERE file_path=? COLLATE NOCASE",(path,)).fetchall()
                    if any(r[0] not in ids for r in collisions):
                        raise ValueError("Current path is registered to another archive")
                    recheck()
                    for row in group:
                        vid=row["version_id"]
                        existing=db.execute("SELECT * FROM digital_records WHERE version_id=?",(vid,)).fetchone()
                        if (existing is None or existing["origin"]!="application" or existing["sha256"]!=digest
                                or existing["size_bytes"]!=candidate.size_bytes):
                            raise ValueError("Digital record no longer agrees with saved association")
                        db.execute("UPDATE existing_archive_locations SET modified_token=? WHERE version_id=?",(candidate.modified_token,vid))
                        db.execute("UPDATE digital_records SET file_path=? WHERE version_id=?",(path,vid))
                        db.execute("INSERT INTO digital_events(version_id,origin,recorded_at,file_path,size_bytes,sha256,hash_matched) VALUES (?,'application',?,?,?,?,?)",
                            (vid,digital._now(),path,candidate.size_bytes,digest,existing["hash_matched"]))
                    recheck()
        return path,len(group)
