"""Closed-edition fast-forward sync with verified rollback and retained history.

Only library/artwork directories are published. Machine-specific queues,
profiles, staging, actual archives and tools never move. The state lease is
held on both editions through validation and publication. A journal becomes
visible before the first live rename; startup rolls back interrupted moves.
"""
from contextlib import closing
import json
import os
import sqlite3
from uuid import uuid4

from .application_layout import ApplicationLayout
from .portable_bootstrap import canonical, check_path, inventory, package_use_lock
from .library_clone import _copy_exact, _copy_recovery, _library, _artwork, _no_sidecars
from .library_sync_journal import (_NAMES, _HISTORY, _PLAN, _exists, _marker, _evidence,
                                   _read_plan, _transactions, history_removal_entries)
from .library_sync_baseline import compare_for_pull, logical_state, read_baselines
from ..library.persistent_artwork_cache import _FILENAME
from ..library.version_transfer_preview import _VERSION_TABLES

def _move(source, target):
    """Same-volume, no-replace publication; flush directory changes where supported."""
    check_path(source)
    check_path(target.parent)
    if _exists(target):
        raise FileExistsError("Sync destination already exists")
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
        move.argtypes = (wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD)
        move.restype = wintypes.BOOL
        if not move(str(source), str(target), 8):  # MOVEFILE_WRITE_THROUGH, no replacement
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        source.rename(target)
        for parent in {source.parent, target.parent}:
            fd = os.open(parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)


def _write(path, value):
    with path.open("xb") as output:
        output.write(canonical(value))
        output.flush()
        os.fsync(output.fileno())


def _states(layout, txn, doc):
    states = {}
    for name in _NAMES:
        live, old, new = (_evidence(p) for p in
                          (layout.root/name, txn/"old"/name, txn/"new"/name))
        before, after = doc["old"][name], doc["new"][name]
        if (live,old,new) == (before,None,after):
            states[name] = 0
        elif (live,old,new) == (None,before,after):
            states[name] = 1
        elif (live,old,new) == (after,before,None):
            states[name] = 2
        else:
            raise ValueError("Sync evidence changed; all remaining copies retained for review")
    return states


def _rollback(layout, txn, doc):
    states = _states(layout, txn, doc)
    for name in reversed(_NAMES):
        if states[name] == 2:
            _move(layout.root/name, txn/"new"/name)
        if states[name] >= 1:
            _move(txn/"old"/name, layout.root/name)
    if _states(layout, txn, doc) != dict.fromkeys(_NAMES,0):
        raise ValueError("Sync rollback verification failed")
    if logical_state(layout) != doc["old_state"]:
        raise ValueError("Recovered target library differs from its original state")
    _move(txn/"rollback-ready", txn/"rolled-back")


def recover_pending_sync(parent, mode):
    """Caller holds the target state lease; called before opening any database."""
    root = check_path(parent) / "GAM-data"
    if not _exists(root):
        return False
    layout = _marker(check_path(root), mode)
    active = [(txn,doc) for txn,doc,outcome in _transactions(layout) if outcome is None]
    if len(active) > 1:
        raise ValueError("Multiple interrupted sync transactions; all data retained")
    for txn,doc in active:
        _rollback(layout, txn, doc)
    return bool(active)


def require_no_pending_sync(layout):
    if any(outcome is None for _,_,outcome in _transactions(layout)):
        raise ValueError("Open the other GAM edition to recover its interrupted synchronization first")


def _rows(db, table, version_id):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(table,)).fetchone():
        return ()
    return tuple(sorted(db.execute(f'SELECT * FROM "{table}" WHERE version_id=?',(version_id,)),key=repr))


def _protected_state(layout, versions):
    result = {}
    with closing(sqlite3.connect(layout.library_database().as_uri()+"?mode=ro&immutable=1",uri=True)) as db:
        for vid in versions:
            row = db.execute("SELECT v.id,v.game_id,g.title,v.platform,v.edition,v.is_preferred FROM game_versions v "
                             "JOIN games g ON v.game_id=g.id WHERE v.id=?",(vid,)).fetchone()
            if row is None:
                raise ValueError("An existing queue or exact profile references a missing game version")
            bound = tuple((table,_rows(db,table,vid)) for table in _VERSION_TABLES)
            packages = ()
            if any(table in ("archive_package_members","gam_package_source_bindings") and records for table,records in bound):
                packages = tuple(sorted(db.execute("SELECT * FROM archive_packages"),key=repr))
            result[vid] = (row,bound,packages,())
    art = layout.artwork_directory() / _FILENAME
    if _exists(art):
        with closing(sqlite3.connect(art.as_uri()+"?mode=ro&immutable=1", uri=True)) as db:
            for vid in versions:
                result[vid] = (*result[vid][:-1], _rows(db,"assignments",vid))
    return result


def _version_ids(layout):
    with closing(sqlite3.connect(layout.library_database().as_uri()+"?mode=ro&immutable=1",uri=True)) as db:
        return {vid for vid, in db.execute("SELECT id FROM game_versions")}


def _artwork_rows(layout, vid):
    path=layout.artwork_directory()/_FILENAME
    if not _exists(path):
        return ()
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro&immutable=1",uri=True)) as db:
        return _rows(db,"assignments",vid)


def _package_ids(members):
    if type(members) is not list or not 2 <= len(members) <= 512:
        raise ValueError("Unrecognized local package members")
    if any(type(m) is not dict or not isinstance(m.get("version_id"),str)
           or not m["version_id"] for m in members):
        raise ValueError("Unrecognized local package member identity")
    ids = {m["version_id"] for m in members}
    if len(ids) != len(members):
        raise ValueError("Duplicate local package member identity")
    return ids


def _protect_local_jobs(target, source, *, additive=False):
    from .standard_data_removal import _sqlite
    from ..library.legacy_cleanup import receipts
    protected = set()
    exact_acquisition = set()
    target_versions,source_versions=_version_ids(target),_version_ids(source)
    for name in ("acquisition.sqlite3","artwork.sqlite3"):
        path = target.directory("queues") / name
        if not _exists(path):
            continue
        _no_sidecars(path)
        _sqlite(path,"queue",target.layout_id)
        with closing(sqlite3.connect(path.as_uri()+"?mode=ro&immutable=1",uri=True)) as db:
            for vid,state,raw,token in db.execute("SELECT version_id,state,request,token FROM pipeline_jobs"):
                if not isinstance(vid,str) or token is not None or state not in ("pending","complete","failed"):
                    raise ValueError("Resolve active or unrecognized local queue work before synchronization")
                if name=="artwork.sqlite3" and state in ("complete","failed") and vid not in target_versions:
                    # A removed catalog version may retain its exact terminal
                    # artwork history. Never resurrect or replace it silently.
                    if vid in source_versions or _artwork_rows(target,vid)!=_artwork_rows(source,vid):
                        raise ValueError("Source changes retained artwork history linked to a removed local version")
                else:
                    protected.add(vid)
                    if name=="acquisition.sqlite3":
                        exact_acquisition.add(vid)
                request = json.loads(raw)
                if type(request) is not dict:
                    raise ValueError("Unrecognized local queue request")
                if "package" in request:
                    package = request["package"]
                    if type(package) is not dict:
                        raise ValueError("Unrecognized local package job")
                    members = _package_ids(package.get("members"))
                    if vid not in members:
                        raise ValueError("Local package job leader is missing")
                    protected.update(members)
                    exact_acquisition.update(members)
    profile = target.root / "acquisition-profile.json"
    if _exists(profile):
        from ..library.application_profiles import _read_json
        doc = _read_json(profile,8*1024**2)
        if type(doc) is not dict or type(doc.get("releases")) is not list:
            raise ValueError("Local source profile needs review before synchronization")
        for entry in doc["releases"]:
            if type(entry) is not dict or not isinstance(entry.get("version_id",""),str):
                raise ValueError("Local source profile needs review before synchronization")
            if entry.get("version_id"):
                protected.add(entry["version_id"])
                exact_acquisition.add(entry["version_id"])
            if entry.get("package_members"):
                members=_package_ids(entry["package_members"])
                protected.update(members)
                exact_acquisition.update(members)
    if any(status != "Exact partial deleted; replacement queued" for _,_,status,_,_ in receipts(target)):
        raise ValueError("Resolve unfinished local legacy cleanup approvals before synchronization")
    if protected:
        before,after=_protected_state(target,protected),_protected_state(source,protected)
        if additive:
            # Artwork workers recheck existing verified assignments before any
            # network operation. Appended cover history is safe for stopped
            # jobs; the previous identity/revisions and acquisition bindings
            # must still survive. Standalone artwork jobs do not depend on
            # archive evidence, but acquisition jobs and exact profiles do.
            changed=any(
                before[vid][0]!=after[vid][0]
                or not set(before[vid][3])<=set(after[vid][3])
                or (vid in exact_acquisition and before[vid][1:3]!=after[vid][1:3])
                for vid in protected)
        else:
            changed=before!=after
        if changed:
            raise ValueError("Source changes a version linked to local queue history or an exact acquisition profile. "
                             "Resolve that evidence before synchronization; no local work was changed.")


def _prepare(source, target, stage, doc, baseline, *, merge=False):
    from .standard_data_removal import _plan
    # Validate both directories against the application's recognized data shapes.
    _plan(target,library_artwork_only=True)
    stage.mkdir()
    old_root,new_root = stage/"old",stage/"new"
    for root in (old_root,new_root):
        root.mkdir()
        _copy_exact(target.root/"layout.json",root/"layout.json")
    for name in _NAMES:
        (new_root/name).mkdir()
    new = ApplicationLayout(new_root,target.mode,target.layout_id)
    if merge:
        from .library_merge import merge_database, merge_artwork
        _copy_exact(target.library_database(),new.library_database())
        gmap,vmap=merge_database(source.library_database(),new.library_database())
        merge_artwork(source,target,new,gmap,vmap)
        # Preserve target's prior cover-replacement backups exactly.
        for entry in target.artwork_directory().iterdir():
            if entry.name!=_FILENAME:
                _copy_exact(entry,new.artwork_directory()/entry.name)
        _copy_recovery(target,new)
        _copy_recovery(source,new,merge=True)
        _protect_local_jobs(target,new,additive=True)
        # A divergent result is not a common ancestor. Keep prior relationship
        # evidence untouched until both logical states actually match.
        doc["result_state"]=logical_state(new)
        if doc["result_state"]==doc["source_state"]:
            baseline["peers"][source.layout_id]={"generation":doc["generation"],"state":doc["source_state"]}
    else:
        _copy_exact(source.library_database(),new.library_database())
        _library(new.library_database())
        art=source.artwork_directory()/_FILENAME
        if _exists(art):
            out=new.artwork_directory()/_FILENAME
            _copy_exact(art,out)
            _artwork(out,source.layout_id,rebind=target.layout_id)
            _artwork(out,target.layout_id)
        _copy_recovery(source,new)
        baseline["peers"][source.layout_id]={"generation":doc["generation"],"state":doc["source_state"]}
    if baseline["peers"] or (target.directory("library")/"sync-baselines.json").exists():
        _write(new.directory("library")/"sync-baselines.json",baseline)
    if read_baselines(new)!=baseline or logical_state(new)!=doc.get("result_state",doc["source_state"]):
        raise ValueError("Staged sync differs from the verified library result")
    _plan(new,library_artwork_only=True)
    doc["new"]={name:_evidence(new_root/name) for name in _NAMES}
    _write(stage/_PLAN,doc)
    for name in ("commit-ready","rollback-ready"):
        (stage/name).mkdir()


def _remove_verified_noop_stage(stage,doc):
    from .standard_data_removal import _plan
    new=_marker(stage/"new",doc["mode"])
    old=_marker(stage/"old",doc["mode"])
    if new.layout_id!=doc["layout_id"] or old.layout_id!=doc["layout_id"]:
        raise ValueError("Staged no-op identity changed")
    files,dirs=_plan(new,library_artwork_only=True)
    if any(_evidence(new.root/name)!=doc["new"][name] for name in _NAMES):
        raise ValueError("Staged no-op evidence changed")
    from .package_maintenance import _digest
    for name,digest in files.items():
        path=check_path(new.root/name,file=True)
        if _digest(path)!=digest:
            raise ValueError("Staged no-op file changed")
        path.unlink()
    for name in sorted(dirs,key=lambda n:n.count("/"),reverse=True):
        check_path(new.root/name).rmdir()
    new.root.rmdir()
    if {p.name for p in old.root.iterdir()}!={"layout.json"}:
        raise ValueError("Unexpected staged rollback content")
    check_path(old.root/"layout.json",file=True).unlink()
    old.root.rmdir()
    if check_path(stage/_PLAN,file=True).read_bytes()!=canonical(doc):
        raise ValueError("Staged plan changed")
    (stage/_PLAN).unlink()
    for name in ("commit-ready","rollback-ready"):
        check_path(stage/name).rmdir()
    stage.rmdir()


def pull_library(source_parent, source_mode, target_parent, target_mode, *, confirmed=False,
                 merge=False, before_publish=None):
    """Publish a verified fast-forward or an explicitly additive merge."""
    if before_publish is not None and (not merge or not callable(before_publish)):
        raise ValueError("Installation callback requires additive merge")
    if confirmed is not True:
        raise PermissionError("Explicit cross-edition synchronization confirmation required")
    if {source_mode,target_mode} != {"standard","portable"}:
        raise ValueError("Select the opposite edition")
    source_parent,target_parent=map(check_path,(source_parent,target_parent))
    if (source_parent == target_parent or source_parent in target_parent.parents
            or target_parent in source_parent.parents):
        raise ValueError("Choose separate source and target directories")
    with package_use_lock(source_parent,state=True), package_use_lock(target_parent,state=True):
        recover_pending_sync(target_parent,target_mode)
        source=ApplicationLayout._open(source_parent/"GAM-data",source_mode,create=False)
        target=ApplicationLayout._open(target_parent/"GAM-data",target_mode,create=False)
        require_no_pending_sync(source)
        status,source_state,target_state,best=compare_for_pull(source,target)
        if status=="same" or not merge and status!="fast-forward":
            if before_publish is not None:
                before_publish()
            return status,None
        if not merge:
            _protect_local_jobs(target,source)
        generation=best["generation"]+1 if best else 2
        if generation >= 2**63:
            raise ValueError("Sync relationship generation limit reached")
        transaction=uuid4().hex
        stage=target_parent/(".gam-sync-stage-"+transaction)
        doc={"format":2 if merge else 1,"layout_id":target.layout_id,"mode":target.mode,"transaction":transaction,
             "source_id":source.layout_id,"source_state":source_state,"old_state":target_state,
             "generation":generation,"old":{name:_evidence(target.root/name) for name in _NAMES}}
        _prepare(source,target,stage,doc,read_baselines(target),merge=merge)
        if logical_state(source) != source_state or logical_state(target) != target_state:
            raise ValueError("Source or target changed before synchronization; staged evidence retained")
        if before_publish is not None:
            before_publish()
            if logical_state(source)!=source_state or logical_state(target)!=target_state:
                raise ValueError("Library changed during installation; staged evidence retained")
        # A semantic no-op with identical complete staged directory evidence
        # needs no publication; remove only the explicitly verified stage.
        if merge and doc["old"]==doc["new"]:
            _remove_verified_noop_stage(stage,doc)
            return "same",None
        history=target.root/_HISTORY
        if not _exists(history):
            history.mkdir()
        txn=check_path(history)/("sync-"+transaction)
        _move(stage,txn)
        try:
            journal,outcome=_read_plan(target,txn)
            if journal != doc or outcome is not None or _states(target,txn,doc) != dict.fromkeys(_NAMES,0):
                raise ValueError("Sync publication evidence differs")
            for name in _NAMES:
                _move(target.root/name,txn/"old"/name)
                _move(txn/"new"/name,target.root/name)
            if _states(target,txn,doc) != dict.fromkeys(_NAMES,2) or logical_state(target) != doc.get("result_state",source_state):
                raise ValueError("Published library or artwork verification failed")
            _move(txn/"commit-ready",txn/"committed")
        except Exception:
            # Interruption after commit marker creation is already a verified success.
            if not _exists(txn/"committed"):
                _rollback(target,txn,doc)
            raise
        return ("merged" if merge else "updated"),txn/"old"
