"""Application-owned personal collection lifecycle with exact reviewed projections."""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime,timezone
import sqlite3
from uuid import uuid4
from . import editor_storage,user_collections
from .manual_library import _checked,_text,_validate
from .version_transfer_preview import _snapshot,_state_token
from .version_transfer import _make_backup,_record_audit,_json,_verify_extension_creation
from .logical_game_merge import _with_audit
from .logical_game_merge_recovery import _check


@dataclass(frozen=True)
class CollectionChange:
    database_path:str
    collection_id:str
    old_name:str
    new_name:str|None
    members:tuple
    state_token:str

    @property
    def changed(self):
        return self.old_name!=self.new_name


def _review(db,path,cid,new_name):
    snapshot=_validate(db)
    rows=dict(snapshot[1])
    groups={r[0]:r[1] for r in rows.get("gam_user_collections",())}
    if cid not in groups:
        raise ValueError("Select an existing personal collection; source collections are read-only")
    if new_name is not None:
        if _text(new_name,"Collection name",True)!=new_name:
            raise ValueError("Noncanonical collection name")
        if any(id!=cid and user_collections.name_key(name)==user_collections.name_key(new_name)
               for id,name in groups.items()):
            raise ValueError("Personal collection with this name already exists")
    return CollectionChange(str(path),cid,groups[cid],new_name,
        tuple(sorted(gid for collection,gid in rows.get("gam_user_collection_members",()) if collection==cid)),
        _state_token(db))


def preview_collection_change(storage,collection_id,*,new_name=None):
    path=_checked(storage)
    cid=_text(collection_id,"Collection ID",True)
    name=_text(new_name,"Collection name",True) if new_name is not None else None
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True,timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        return _review(db,path,cid,name)


def _project(snapshot,plan):
    schema,tables=snapshot
    rows=dict(tables)
    cid=plan.collection_id
    rows["gam_user_collections"]=tuple(r for r in rows["gam_user_collections"] if r[0]!=cid)
    if plan.new_name is None:
        rows["gam_user_collection_members"]=tuple(r for r in rows["gam_user_collection_members"] if r[0]!=cid)
    else:
        rows["gam_user_collections"]=tuple(sorted((*rows["gam_user_collections"],
            (cid,plan.new_name,user_collections.name_key(plan.new_name))),key=repr))
    return schema,tuple((name,rows[name]) for name,_ in tables)


def execute_collection_change(storage,plan,*,confirmed=False):
    if confirmed is not True:
        raise PermissionError("Collection change requires explicit confirmation")
    if type(plan) is not CollectionChange:
        raise TypeError("An explicit collection preview is required")
    path=_checked(storage)
    if str(path)!=plan.database_path:
        raise ValueError("Collection review belongs to a different library")
    with storage.advanced_admission(),closing(sqlite3.connect(path.as_uri()+"?mode=rw",uri=True,timeout=10)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        try:
            db.execute("BEGIN IMMEDIATE")
            current=_review(db,path,plan.collection_id,plan.new_name)
            if current!=plan:
                raise ValueError("Library changed since collection review; review again")
            if not plan.changed:
                return False
            before=_snapshot(db)
            backup=_make_backup(path,storage.backups,plan.state_token,operation="manual",storage_context=storage)
            editor_storage.create_extension(db)
            setup=_snapshot(db)
            _verify_extension_creation(before,setup)
            projected=_project(setup,plan)
            cid=plan.collection_id
            def evidence(snapshot):
                rows=dict(snapshot[1])
                return {"backup_filename":backup.name,"collection_id":cid,
                        "collection":[r for r in rows["gam_user_collections"] if r[0]==cid],
                        "memberships":[r for r in rows["gam_user_collection_members"] if r[0]==cid]}
            audit=(uuid4().hex,"manual_delete_collection" if plan.new_name is None else "manual_rename_collection",
                   _json(("collection:"+cid,)),_json(evidence(before)),_json(evidence(projected)),
                   datetime.now(timezone.utc).isoformat())
            if plan.new_name is None:
                if db.execute("DELETE FROM gam_user_collection_members WHERE collection_id=?",(cid,)).rowcount!=len(plan.members):
                    raise RuntimeError("Reviewed collection membership changed")
                count=db.execute("DELETE FROM gam_user_collections WHERE id=?",(cid,)).rowcount
            else:
                count=db.execute("UPDATE gam_user_collections SET name=?,name_key=? WHERE id=?",
                                 (plan.new_name,user_collections.name_key(plan.new_name),cid)).rowcount
            if count!=1:
                raise RuntimeError("Reviewed collection changed")
            _record_audit(db,audit)
            if _snapshot(db)!=_with_audit(projected,audit):
                raise RuntimeError("Collection operation would change unrelated records")
            _check(db)
            _checked(storage)
            storage.checked_operation_backup(backup)
            storage.validate_projection(db,backup)
            db.commit()
            return True
        except BaseException:
            db.rollback()
            raise
