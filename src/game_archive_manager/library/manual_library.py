"""Application-owned, previewed manual additions, preferences and personal group edits.

No game files, source memberships, archive receipts, or queue identities are
rewritten. The current full snapshot must match the confirmed preview, and the
post-write snapshot must equal the exact independently projected row changes.
"""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from uuid import uuid4

from .application_title_storage import ApplicationTitleStorage
from . import editor_storage, user_collections
from .console_aliases import canonical_console
from .title_identity import version_key, game_title_keys
from .title_aliases import source_game_ids, read_aliases
from .import_provenance import moved_import_keys
from .version_transfer_preview import _snapshot, _state_token, _KNOWN_TABLES
from .version_transfer import _make_backup, _record_audit, _json, _verify_extension_creation
from .logical_game_merge import _selected_rows, _with_audit
from .logical_game_merge_recovery import _check

OPERATIONS = {"create_game", "add_version", "set_preferred", "create_collection",
              "add_to_collection", "remove_from_collection"}
AUDIT_OPERATIONS = frozenset("manual_" + op for op in OPERATIONS)

@dataclass(frozen=True)
class ManualRequest:
    operation: str
    game_id: str
    version_id: str = ""
    title: str = ""
    platform: str = ""
    edition: str = ""
    collection_id: str = ""
    collection_name: str = ""

@dataclass(frozen=True)
class ManualPreview:
    database_path: str
    request: ManualRequest
    state_token: str
    description: str
    changed: bool

@dataclass(frozen=True)
class ManualResult:
    game_id: str
    version_id: str
    collection_id: str
    changed: bool
    backup_path: str | None = None
    audit_id: str | None = None

def _text(value, label, required=False):
    if not isinstance(value,str) or len(value)>512 or any(ord(c)<32 for c in value):
        raise ValueError("Invalid " + label)
    value = " ".join(value.split())
    if required and not value:
        raise ValueError(label + " is required")
    return value

def _platform(value):
    value = _text(value,"console",True)
    return canonical_console(value) or value

def _platform_key(value):
    return (canonical_console(value) or value).casefold()

def _request(operation, game_id="", version_id="", title="", platform="", edition="",
             collection_id="", collection_name=""):
    if operation not in OPERATIONS:
        raise ValueError("Unknown manual library operation")
    return ManualRequest(operation,
        str(uuid4()) if operation=="create_game" else _text(game_id,"game ID",True),
        str(uuid4()) if operation in {"create_game","add_version"} else _text(version_id,"version ID"),
        _text(title,"game title",operation=="create_game"),
        _platform(platform) if operation in {"create_game","add_version"} else "",
        _text(edition,"edition"),
        str(uuid4()) if operation=="create_collection" else _text(collection_id,"collection ID"),
        _text(collection_name,"collection name",operation=="create_collection"))

def _checked(storage):
    if type(storage) is not ApplicationTitleStorage:
        raise PermissionError("Exact application-owned library storage required")
    return storage.checked_advanced_target(storage.database,storage.backups)

def _validate(db):
    _check(db)
    user_collections.validate_schema(db)
    schema, tables = _snapshot(db)
    if any(k=="table" and not n.startswith("sqlite_") and n not in _KNOWN_TABLES
           or k=="view" or k=="trigger" and n not in {"gam_package_binding_no_update","gam_package_binding_no_delete"}
           for k,n,_,_ in schema):
        raise ValueError("Unreviewed library schema; manual edit refused")
    return schema,tables

def _title_keys(title,platforms):
    import re
    keys=set(game_title_keys(title,platforms))
    match=re.search(r"\s*\(([^()]+)\)\s*$",title)
    if match:
        qualifier=match.group(1).strip()
        if qualifier.casefold().endswith(" version"):
            qualifier=qualifier[:-8].strip()
        canonical=canonical_console(qualifier)
        if canonical and any(canonical_console(platform)==canonical for platform in platforms):
            keys.add(" ".join(title[:match.start()].casefold().split()))
    return keys

def _duplicate_candidates(db,title,platform):
    # Preserve the established canonical/alias logic and also check alternative
    # console names, so manually choosing an alias cannot create a duplicate.
    candidates=set(source_game_ids(db,title,platform))
    keys=_title_keys(title,(platform,))
    games={}
    for gid,name,console in db.execute("SELECT g.id,g.title,v.platform FROM games g LEFT JOIN game_versions v ON g.id=v.game_id"):
        _,platforms=games.setdefault(gid,(name,[]))
        if console is not None: platforms.append(console)
    for gid,(name,platforms) in games.items():
        if keys & _title_keys(name,platforms):
            candidates.add(gid)
    for gid,name,scope in read_aliases(db):
        if scope and _platform_key(scope)==_platform_key(platform):
            if _title_keys(name,(scope,)) & keys:
                candidates.add(gid)
        elif not scope and keys & _title_keys(name,games.get(gid,("",[]))[1]):
            candidates.add(gid)
    return candidates

def _plan(db,path,r):
    if not isinstance(r, ManualRequest) or r.operation not in OPERATIONS:
        raise ValueError("Invalid manual library request")
    for value,label,required in (
        (r.game_id,"game ID",True),(r.version_id,"version ID",r.operation in {"create_game","add_version","set_preferred"}),
        (r.title,"title",r.operation=="create_game"),(r.platform,"console",r.operation in {"create_game","add_version"}),
        (r.edition,"edition",False),(r.collection_id,"collection ID",r.operation in {"create_collection","add_to_collection","remove_from_collection"}),
        (r.collection_name,"collection name",r.operation=="create_collection"),
    ):
        if _text(value,label,required)!=value:
            raise ValueError("Manual request contains noncanonical text")
    if r.operation in {"create_game","add_version"} and _platform(r.platform)!=r.platform:
        raise ValueError("Manual console must be canonical")
    snapshot=_validate(db)
    rows=dict(snapshot[1])
    games=dict(rows["games"])
    versions=tuple(v for v in rows["game_versions"] if v[1]==r.game_id)
    if r.operation=="create_game":
        if r.game_id in games or any(v[0]==r.version_id for v in rows["game_versions"]):
            raise ValueError("New identity already exists")
        if _duplicate_candidates(db,r.title,r.platform):
            raise ValueError("Game already exists or matches a saved alias; add a console version instead")
        if any(k==version_key(r.title,r.platform)[0] and _platform_key(p)==_platform_key(r.platform)
               for k,p in moved_import_keys(db)):
            raise ValueError("Title matches historical import evidence; review existing identity")
        return f"Add {r.title} ({r.platform})" , True
    if r.game_id not in games or not versions or sum(v[4]==1 for v in versions)!=1:
        raise ValueError("Selected game or preferred version is invalid")
    name=games[r.game_id]
    if r.operation=="add_version":
        if any(v[0]==r.version_id for v in rows["game_versions"]):
            raise ValueError("New version identity already exists")
        same=[v for v in versions if _platform_key(v[2])==_platform_key(r.platform)]
        if any(not v[3] or not r.edition or v[3].casefold()==r.edition.casefold() for v in same):
            raise ValueError("Console version already exists; choose a distinct explicit edition")
        if _duplicate_candidates(db,name,r.platform)-{r.game_id}:
            raise ValueError("Another saved identity or alias matches this version; review in Title Editor")
        if any(k==version_key(name,r.platform)[0] and _platform_key(p)==_platform_key(r.platform)
               for k,p in moved_import_keys(db)):
            raise ValueError("Version matches historical import evidence; review existing identity")
        return f"Add {r.platform} version of {name}", True
    if r.operation=="set_preferred":
        version=next((v for v in versions if v[0]==r.version_id),None)
        if version is None:
            raise ValueError("Preferred version must belong to the selected game")
        return f"Make {version[2]} {version[3]} preferred for {name}", not bool(version[4])
    collections={row[0]: row[1] for row in rows.get("gam_user_collections",())}
    member=(r.collection_id,r.game_id) in rows.get("gam_user_collection_members",())
    if r.operation=="create_collection":
        if r.collection_id in collections or any(user_collections.name_key(n)==user_collections.name_key(r.collection_name) for n in collections.values()):
            raise ValueError("Personal collection already exists")
        return f"Create personal collection {r.collection_name} and include {name}", True
    if r.collection_id not in collections:
        raise ValueError("Choose an existing personal collection; source packages are read-only")
    add=r.operation=="add_to_collection"
    return f"{'Add' if add else 'Remove'} {name} {'to' if add else 'from'} {collections[r.collection_id]}", member != add

def preview_manual_edit(storage, operation, **kwargs):
    path=_checked(storage)
    request=_request(operation,**kwargs)
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        description, changed=_plan(db,path,request)
        return ManualPreview(str(path),request,_state_token(db),description,changed)

def _projection(snapshot,r):
    schema,tables=snapshot
    rows=dict(tables)
    def append(table,row): rows[table]=(*rows[table],row)
    if r.operation=="create_game":
        append("games",(r.game_id,r.title))
        append("game_versions",(r.version_id,r.game_id,r.platform,r.edition,1))
    elif r.operation=="add_version":
        append("game_versions",(r.version_id,r.game_id,r.platform,r.edition,0))
    elif r.operation=="set_preferred":
        rows["game_versions"]=tuple((*v[:4],int(v[0]==r.version_id)) if v[1]==r.game_id else v
                                    for v in rows["game_versions"])
    elif r.operation=="create_collection":
        append("gam_user_collections",(r.collection_id,r.collection_name,user_collections.name_key(r.collection_name)))
        append("gam_user_collection_members",(r.collection_id,r.game_id))
    elif r.operation=="add_to_collection":
        append("gam_user_collection_members",(r.collection_id,r.game_id))
    elif r.operation=="remove_from_collection":
        rows["gam_user_collection_members"]=tuple(v for v in rows["gam_user_collection_members"]
                                                   if v!=(r.collection_id,r.game_id))
    return schema,tuple((n,tuple(sorted(rows[n],key=repr))) for n,_ in tables)

def _write(db,r):
    if r.operation=="create_game":
        db.execute("INSERT INTO games VALUES (?,?)",(r.game_id,r.title))
        db.execute("INSERT INTO game_versions VALUES (?,?,?,?,1)",(r.version_id,r.game_id,r.platform,r.edition))
    elif r.operation=="add_version":
        db.execute("INSERT INTO game_versions VALUES (?,?,?,?,0)",(r.version_id,r.game_id,r.platform,r.edition))
    elif r.operation=="set_preferred":
        db.execute("UPDATE game_versions SET is_preferred=0 WHERE game_id=?",(r.game_id,))
        db.execute("UPDATE game_versions SET is_preferred=1 WHERE id=? AND game_id=?",(r.version_id,r.game_id))
    elif r.operation=="create_collection":
        db.execute("INSERT INTO gam_user_collections VALUES (?,?,?)",
                   (r.collection_id,r.collection_name,user_collections.name_key(r.collection_name)))
        db.execute("INSERT INTO gam_user_collection_members VALUES (?,?)",(r.collection_id,r.game_id))
    elif r.operation=="add_to_collection":
        db.execute("INSERT INTO gam_user_collection_members VALUES (?,?)",(r.collection_id,r.game_id))
    elif r.operation=="remove_from_collection":
        db.execute("DELETE FROM gam_user_collection_members WHERE collection_id=? AND game_id=?",
                   (r.collection_id,r.game_id))

def _collection_schema(db, setup):
    if not user_collections.validate_schema(db):
        user_collections.create_schema(db)
        extended=_snapshot(db)
        if (not set(setup[0]) <= set(extended[0]) or
            any(kind not in {"table","index"} or table not in user_collections.TABLE_SQL
                for kind,_,table,_ in set(extended[0])-set(setup[0])) or
            dict(extended[1])!={**dict(setup[1]),**{n:() for n in user_collections.TABLE_SQL}}):
            raise RuntimeError("Collection schema creation changed existing rows")
        return extended
    return setup


def _manual_audit(before, projected, r, backup, description):
    meta={"backup_filename":backup.name,"description":description,"collection_id":r.collection_id}
    def evidence(snapshot):
        return {**meta,**_selected_rows(snapshot,(r.game_id,)),
                "collection_memberships":[row for row in dict(snapshot[1]).get("gam_user_collection_members",()) if row[1]==r.game_id]}
    return (uuid4().hex,"manual_"+r.operation,_json((r.game_id,)),
            _json(evidence(before)),_json(evidence(projected)),datetime.now(timezone.utc).isoformat())


def execute_manual_edit(storage,preview,*,confirmed=False):
    if confirmed is not True:
        raise PermissionError("Manual edit requires explicit confirmation")
    if type(preview) is not ManualPreview or type(preview.request) is not ManualRequest:
        raise TypeError("An explicit manual edit preview is required")
    path=_checked(storage)
    if str(path)!=preview.database_path:
        raise ValueError("Manual edit belongs to a different library")
    r=preview.request
    if r.operation not in OPERATIONS:
        raise ValueError("Unknown manual operation")
    with storage.advanced_admission(), closing(sqlite3.connect(path.as_uri()+"?mode=rw",uri=True,timeout=10)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        try:
            db.execute("BEGIN IMMEDIATE")
            description,changed=_plan(db,path,r)
            if (description,changed,_state_token(db))!=(preview.description,preview.changed,preview.state_token):
                raise ValueError("Library changed since manual edit review; review again")
            if not changed:
                return ManualResult(r.game_id,r.version_id,r.collection_id,False)
            before=_snapshot(db)
            backup=_make_backup(path,storage.backups,preview.state_token,operation="manual",storage_context=storage)
            editor_storage.create_extension(db)
            setup=_snapshot(db)
            _verify_extension_creation(before,setup)
            if r.operation=="create_collection":
                setup=_collection_schema(db,setup)
            projected=_projection(setup,r)
            audit=_manual_audit(before,projected,r,backup,description)
            expected=_with_audit(projected,audit)
            _write(db,r)
            _record_audit(db,audit)
            if _snapshot(db)!=expected:
                raise RuntimeError("Manual edit would change unrelated library records")
            _check(db)
            _checked(storage)
            storage.checked_operation_backup(backup)
            storage.validate_projection(db,backup)
            db.commit()
            return ManualResult(r.game_id,r.version_id,r.collection_id,True,str(backup),audit[0])
        except BaseException:
            db.rollback()
            raise

@dataclass(frozen=True)
class ManualBatchPreview:
    database_path: str
    requests: tuple[ManualRequest, ...]
    collection_id: str
    collection_name: str
    state_token: str
    description: str


def _batch_plan(db,path,requests,collection_id,collection_name):
    if type(requests) is not tuple or not 1 <= len(requests) <= 50:
        raise ValueError("Enter between 1 and 50 games")
    if _text(collection_id,"collection ID")!=collection_id or _text(collection_name,"collection name")!=collection_name:
        raise ValueError("Invalid collection request")
    if collection_name and not collection_id:
        raise ValueError("New collection identity required")
    keys=set()
    game_ids=set()
    version_ids=set()
    descriptions=[]
    for r in requests:
        if (type(r) is not ManualRequest or r.operation!="create_game" or
            r.collection_id or r.collection_name or r.game_id in game_ids or r.version_id in version_ids):
            raise ValueError("Invalid batch game identity")
        description,_=_plan(db,path,r)
        current=_title_keys(r.title,(r.platform,))
        if current & keys:
            raise ValueError("Duplicate titles in batch; add another console version separately")
        keys.update(current)
        game_ids.add(r.game_id)
        version_ids.add(r.version_id)
        descriptions.append(description)
    collections=dict(user_collections.list_collections(db))
    if collection_name:
        if collection_id in collections or any(user_collections.name_key(n)==user_collections.name_key(collection_name)
                                               for n in collections.values()):
            raise ValueError("Collection already exists; select it instead")
        label="Create collection "+collection_name
    elif collection_id:
        if collection_id not in collections:
            raise ValueError("Selected collection no longer exists")
        label="Add to collection "+collections[collection_id]
    else:
        label="No collection"
    return "\n".join([f"Add {len(requests)} game(s). {label}.",*descriptions[:10]]+
                     ([f"... and {len(requests)-10} more"] if len(requests)>10 else []))


def preview_manual_batch(storage, games, *, collection_id="", collection_name=""):
    path=_checked(storage)
    if collection_id and collection_name:
        raise ValueError("Choose an existing or new collection, not both")
    collection_name=_text(collection_name,"collection name")
    collection_id=str(uuid4()) if collection_name else _text(collection_id,"collection ID")
    requests=tuple(_request("create_game",**game) for game in games)
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        description=_batch_plan(db,path,requests,collection_id,collection_name)
        return ManualBatchPreview(str(path),requests,collection_id,collection_name,_state_token(db),description)


def execute_manual_batch(storage, preview, *, confirmed=False):
    """Commit all new games and their shared collection in one guarded transaction."""
    if confirmed is not True:
        raise PermissionError("Manual batch requires explicit confirmation")
    if type(preview) is not ManualBatchPreview:
        raise TypeError("An explicit manual batch preview is required")
    path=_checked(storage)
    if str(path)!=preview.database_path:
        raise ValueError("Manual batch belongs to a different library")
    with storage.advanced_admission(), closing(sqlite3.connect(path.as_uri()+"?mode=rw",uri=True,timeout=10)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        try:
            db.execute("BEGIN IMMEDIATE")
            if _state_token(db)!=preview.state_token:
                raise ValueError("Library changed since batch review; review again")
            if _batch_plan(db,path,preview.requests,preview.collection_id,preview.collection_name)!=preview.description:
                raise ValueError("Manual batch changed since review")
            before=_snapshot(db)
            backup=_make_backup(path,storage.backups,preview.state_token,operation="manual",storage_context=storage)
            editor_storage.create_extension(db)
            projected=_snapshot(db)
            _verify_extension_creation(before,projected)
            if preview.collection_name:
                projected=_collection_schema(db,projected)
            operations=[]
            for index,r in enumerate(preview.requests):
                operations.append(r)
                if preview.collection_id:
                    new=index==0 and bool(preview.collection_name)
                    operations.append(ManualRequest("create_collection" if new else "add_to_collection",r.game_id,
                                      collection_id=preview.collection_id,collection_name=preview.collection_name if new else ""))
            for r in operations:
                description,changed=_plan(db,path,r)
                if not changed:
                    raise RuntimeError("Unexpected duplicate operation in manual batch")
                next_projection=_projection(projected,r)
                audit=_manual_audit(projected,next_projection,r,backup,description)
                projected=_with_audit(next_projection,audit)
                _write(db,r)
                _record_audit(db,audit)
            if _snapshot(db)!=projected:
                raise RuntimeError("Manual batch would change unrelated library records")
            _check(db)
            _checked(storage)
            storage.checked_operation_backup(backup)
            storage.validate_projection(db,backup)
            db.commit()
            return tuple(r.game_id for r in preview.requests)
        except BaseException:
            db.rollback()
            raise


def valid_manual_history(operation, subjects, before_json, after_json):
    import json,re
    if operation not in AUDIT_OPERATIONS or len(subjects)!=1:
        return False
    try:
        before=json.loads(before_json)
        after=json.loads(after_json)
        fields={"backup_filename","description","collection_id","games","game_versions","collection_memberships"}
        if set(before)!=fields or set(after)!=fields:
            return False
        if not re.fullmatch(r"master_library[.]pre_manual[.][0-9a-f]{32}[.]sqlite3",before["backup_filename"]):
            return False
        if any(before[k]!=after[k] for k in ("backup_filename","description","collection_id")):
            return False
        gid=subjects[0]
        for evidence in (before,after):
            if (not isinstance(evidence["games"],list) or
                not isinstance(evidence["game_versions"],list) or
                not isinstance(evidence["collection_memberships"],list) or
                any(len(row)!=2 or row[0]!=gid for row in evidence["games"]) or
                any(len(row)!=5 or row[1]!=gid for row in evidence["game_versions"]) or
                any(len(row)!=2 or row[1]!=gid for row in evidence["collection_memberships"])):
                return False
        return True
    except (TypeError,ValueError,KeyError,AttributeError):
        return False
