from __future__ import annotations

"""Staged, additive library merge. Never rewrite target identity or provenance.

All writers operate on a private target copy under the two state leases. Only
exact unambiguous identities may converge; differing evidence requires review.
The original source remains untouched, including its original independent IDs.
"""
from collections import defaultdict
from contextlib import closing
import json
import sqlite3

from .library_clone import _library, _artwork, _copy_exact
from ..library.title_identity import game_title_keys
from ..library.console_aliases import canonical_console
from ..library.title_aliases import source_game_ids, read_aliases, alias_matches
from ..library.persistent_artwork_cache import _FILENAME, _STORE_SCHEMA, _APP_ID, _validate_content


class MergeConflict(ValueError):
    """An incompatible identity or record, with both closed libraries retained."""


def _norm(value):
    return " ".join(value.casefold().split())


def _tables(db):
    return {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _rows(db, table):
    return tuple(db.execute(f'SELECT * FROM "{table}"')) if table in _tables(db) else ()


def _sql(db, table):
    from ..library.editor_storage import _sql_key
    row = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    return _sql_key(row[0]) if row else None


def _extend(db, source):
    """Create optional modules using application-owned DDL only."""
    from ..library import editor_storage, user_collections, package_source_bindings, package_database
    from ..library.transactional_import import _create_import_table
    from ..library.editor_rename import LibraryTitleEditor
    from ..library.digital import DigitalArchive
    from ..library.existing_archive import _table
    from ..library.migrated_source_cleanup import _schema
    source_tables = _tables(source)
    for names, create in (
        (set(editor_storage.TABLE_SQL), lambda: editor_storage.create_extension(db)),
        (set(user_collections.TABLE_SQL), lambda: user_collections.create_schema(db)),
        ({"archive_packages", "archive_package_members"}, lambda: package_database._create_tables(db)),
        ({"gam_package_binding_metadata", "gam_package_source_bindings"}, lambda: package_source_bindings._initialize(db, True)),
        ({"spreadsheet_import_rows"}, lambda: _create_import_table(db)),
        ({"game_title_aliases"}, lambda: LibraryTitleEditor._alias_table(db)),
        ({"digital_file_manifests"}, lambda: DigitalArchive._manifest_table(db, create=True)),
        ({"existing_archive_locations"}, lambda: _table(db, create=True)),
        ({"migration_retained_sources"}, lambda: _schema(db, create=True)),
    ):
        if source_tables & names and not names <= _tables(db):
            create()
    for table in source_tables - {"sqlite_sequence"}:
        if _sql(db, table) != _sql(source, table):
            raise MergeConflict(f"Table schema differs: {table}. Update both editions before retrying.")


def _catalog(db):
    games = dict(_rows(db, "games"))
    versions = defaultdict(list)
    keys = defaultdict(set)
    for row in _rows(db, "game_versions"):
        if row[1] not in games:
            raise MergeConflict("A console version has no game.")
        versions[row[1]].append(row)
    for gid, title in games.items():
        rows = versions[gid]
        if not rows or sum(r[4] for r in rows) != 1 or len({_version_key(r) for r in rows}) != len(rows):
            raise MergeConflict(f"Review duplicate or missing preferred console for {title}.")
        for key in game_title_keys(title, (r[2] for r in rows)):
            keys[key].add(gid)
    return games, versions, keys


def _version_key(row):
    return (_norm(canonical_console(row[2]) or row[2]), _norm(row[3]))


class _Union:
    def __init__(self, db, *, skip=()):
        self.db = db
        self.rows = {table: set(_rows(db, table)) for table in _tables(db) - {"sqlite_sequence",*skip}}
        self.keys = {}
        self.by_key = {}
        for table, rows in self.rows.items():
            columns = sorted((r[5], r[0]) for r in db.execute(f'PRAGMA table_info("{table}")') if r[5])
            if not columns:
                raise MergeConflict(f"Unreviewed row identity: {table}")
            self.keys[table] = tuple(i for _, i in columns)
            self.by_key[table] = {self.key(table, r): r for r in rows}

    def key(self, table, row):
        return tuple(row[i] for i in self.keys[table])

    def add(self, table, row, *, equivalent=None, existing_only=False):
        row = tuple(row)
        key = self.key(table, row)
        current = self.by_key[table].get(key)
        if current == row or (current is not None and equivalent and equivalent(current, row)):
            return
        if current is not None or existing_only:
            raise MergeConflict(f"Conflicting {table} record ({', '.join(map(str, key))}).")
        try:
            self.db.execute(f'INSERT INTO "{table}" VALUES ({",".join("?" for _ in row)})', row)
        except sqlite3.IntegrityError as exc:
            raise MergeConflict(f"Conflicting {table} identity or evidence ({', '.join(map(str, key))}).") from exc
        self.rows[table].add(row)
        self.by_key[table][key] = row

    def verify(self):
        if any(set(_rows(self.db, table)) != expected for table, expected in self.rows.items()):
            raise MergeConflict("Staged merge differs from its additive row projection.")


def _merge_catalog(db, source, union):
    target_games, target_versions, target_keys = _catalog(db)
    source_games, source_versions, _ = _catalog(source)
    all_target_vids = {r[0]: r for rs in target_versions.values() for r in rs}
    aliases = read_aliases(db)
    owner_platforms = {gid: tuple(r[2] for r in rows) for gid,rows in target_versions.items()}
    historical = {subject for row in union.rows.get("gam_editor_audit",()) for subject in json.loads(row[2])}
    gmap, vmap = {}, {}
    # Preflight against the original target, not games added earlier in this merge.
    # Two independent source identities must never converge onto one target ID.
    used = set()
    for gid, title in source_games.items():
        keys = game_title_keys(title, (r[2] for r in source_versions[gid]))
        candidates = set().union(*(target_keys.get(k,set()) for k in keys))
        for row in source_versions[gid]:
            candidates.update(owner for owner,name,scope in aliases
                              if alias_matches(name,scope,title,row[2],owner_platforms.get(owner,())))
        if gid in target_games:
            if target_games[gid] != title:
                raise MergeConflict(f"Different saved title for shared identity: {title} / {target_games[gid]}.")
            dest = gid
        elif gid in historical:
            raise MergeConflict(f"Review previously edited or retired game identity: {title}.")
        elif candidates:
            if len(candidates) != 1:
                raise MergeConflict(f"Multiple saved identities match {title}. Review titles and aliases first.")
            dest = next(iter(candidates))
            # No alias or fuzzy-title match grants authority to collapse IDs.
            if target_games[dest] != title or not (
                {_version_key(r) for r in source_versions[gid]} &
                {_version_key(r) for r in target_versions[dest]}
            ):
                raise MergeConflict(f"Possible duplicate {title}; exact title and common console/edition must agree.")
        else:
            dest = gid
        if dest in used:
            raise MergeConflict(f"Multiple source identities would converge on {title}.")
        used.add(dest)
        gmap[gid] = dest
        matched = {_version_key(r):r for r in target_versions.get(dest,())}
        for row in source_versions[gid]:
            vid,_,platform,edition,preferred = row
            old = all_target_vids.get(vid)
            same = matched.get(_version_key(row))
            if old is not None and (old[1]!=dest or old[2:4]!=(platform,edition) or same!=old):
                raise MergeConflict(f"Console identity differs for {title} ({platform}).")
            if same is not None:
                if same[2:4]!=(platform,edition):
                    raise MergeConflict(f"Console spelling or edition differs for {title} ({platform}).")
                if old is not None and old[4]!=preferred:
                    raise MergeConflict(f"Preferred console differs for {title} ({platform}).")
                vmap[vid]=same[0]
            else:
                if vid in historical:
                    raise MergeConflict(f"Review previously edited or retired console identity: {title} ({platform}).")
                vmap[vid]=vid
    if len(set(vmap.values())) != len(vmap):
        raise MergeConflict("Multiple source console identities would converge.")
    for gid,title in source_games.items():
        dest=gmap[gid]
        union.add("games",(dest,title))
        for vid,_,platform,edition,preferred in source_versions[gid]:
            mapped=vmap[vid]
            if mapped not in all_target_vids:
                union.add("game_versions",(mapped,dest,platform,edition,preferred if dest not in target_games else 0))
    return gmap,vmap


def _mapped(value, mapping):
    return mapping.get(value,value)


def merge_database(source_path, staged_path):
    _library(source_path)
    _library(staged_path)
    with closing(sqlite3.connect(source_path.as_uri()+"?mode=ro&immutable=1",uri=True)) as source, \
         closing(sqlite3.connect(staged_path.as_uri()+"?mode=rw",uri=True)) as db:
        source.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        try:
            _extend(db,source)
            union=_Union(db)
            gmap,vmap=_merge_catalog(db,source,union)
            changed_games={gid for gid,dest in gmap.items() if gid!=dest}
            changed_versions={vid for vid,dest in vmap.items() if vid!=dest}
            order=("gam_editor_meta","gam_package_binding_metadata","digital_records","digital_file_manifests",
                   "physical_copies","archive_packages","archive_package_members","gam_package_source_bindings",
                   "existing_archive_locations","spreadsheet_import_rows","game_title_aliases",
                   "gam_user_collections","gam_user_collection_members","gam_editor_separate",
                   "gam_editor_deferred","gam_editor_deferred_subjects","gam_editor_audit","migration_retained_sources")
            allowed={"games","game_versions","digital_events","sqlite_sequence",*order}
            if _tables(source)-allowed or set(union.rows)-allowed:
                raise MergeConflict("Unreviewed library extension; no records merged.")
            # Exact source package evidence can deduplicate an independently imported package.
            pmap={}
            existing_packages={r[1]+chr(0)+r[2]+chr(0)+r[5]:r for r in union.rows.get("archive_packages",())}
            for row in _rows(source,"archive_packages"):
                old=existing_packages.get(row[1]+chr(0)+row[2]+chr(0)+row[5])
                if old and (old[1:]!=row[1:] or (row[0],) in union.by_key["archive_packages"] and old[0]!=row[0]):
                    raise MergeConflict(f"Archive package provenance differs: {row[1]}.")
                pmap[row[0]]=old[0] if old else row[0]
            cmap={}
            collections={r[2]:r for r in union.rows.get("gam_user_collections",())}
            for row in _rows(source,"gam_user_collections"):
                old=collections.get(row[2])
                if old and (row[0],) in union.by_key["gam_user_collections"] and old[0]!=row[0]:
                    raise MergeConflict(f"Collection identity differs: {row[1]}.")
                cmap[row[0]]=old[0] if old else row[0]
            remapped=bool(changed_games or changed_versions)
            for table in order:
                for original in _rows(source,table):
                    row=list(original)
                    existing_only=False
                    equivalent=None
                    if table in ("digital_records","digital_file_manifests","physical_copies","existing_archive_locations"):
                        row[0]=_mapped(row[0],vmap)
                        if table=="existing_archive_locations" and row[7] is not None:
                            row[7]=_mapped(row[7],pmap)
                    elif table=="archive_packages":
                        row[0]=pmap[row[0]]
                    elif table in ("archive_package_members","gam_package_source_bindings"):
                        row[0],row[1]=_mapped(row[0],pmap),_mapped(row[1],vmap)
                        # A converged package must have the same reviewed membership,
                        # and a remapped member never rewrites immutable source bindings.
                        existing_only=tuple(row)!=original
                    elif table=="spreadsheet_import_rows":
                        row[3],row[4]=_mapped(row[3],gmap),_mapped(row[4],vmap)
                        # The two IDs are local foreign keys, not source evidence;
                        # preserve all original spreadsheet cells, digest and row.
                        # Same exact source row/evidence imported independently at a
                        # different time. Keep the target's original timestamp.
                        equivalent=lambda a,b:a[:-1]==b[:-1]
                    elif table=="game_title_aliases":
                        if row[1] in changed_games:
                            raise MergeConflict(f"Review saved alias {row[2]} before deduplicating its game.")
                        # Avoid introducing a second owner for a canonical/alias name.
                        candidates=source_game_ids(db,row[2],row[3])
                        if candidates-{row[1]}:
                            raise MergeConflict(f"Alias {row[2]} matches another saved game.")
                    elif table=="gam_user_collections":
                        row[0]=cmap[row[0]]
                        equivalent=lambda a,b:a[0]==b[0] and a[2]==b[2]
                    elif table=="gam_user_collection_members":
                        row[0],row[1]=_mapped(row[0],cmap),_mapped(row[1],gmap)
                    elif table=="gam_editor_separate" and changed_games.intersection(row[:2]):
                        raise MergeConflict("An explicit keep-separate decision would change identity.")
                    elif table=="gam_editor_deferred_subjects" and row[1] in changed_games:
                        raise MergeConflict("A deferred title decision would change identity.")
                    elif table=="gam_editor_audit":
                        subjects=json.loads(row[2])
                        if type(subjects) is not list or any(type(x) is not str for x in subjects):
                            raise MergeConflict("Unrecognized title audit subjects.")
                        if changed_games.intersection(subjects):
                            raise MergeConflict("A historical title edit would require rewriting its original identity.")
                    elif table=="migration_retained_sources" and remapped:
                        existing_only=True
                    union.add(table,row,equivalent=equivalent,existing_only=existing_only)
            # Event IDs are local counters, not cross-edition identities. Keep
            # every target ID; add only distinct event evidence with new IDs.
            events=union.rows["digital_events"]
            known={r[1:] for r in events}
            seq=db.execute("SELECT seq FROM sqlite_sequence WHERE name='digital_events'").fetchone()
            next_id=max([r[0] for r in events]+[seq[0] if seq else 0])
            for row in _rows(source,"digital_events"):
                evidence=(_mapped(row[1],vmap),*row[2:])
                if evidence not in known:
                    next_id+=1
                    union.add("digital_events",(next_id,*evidence))
                    known.add(evidence)
            # Shared package IDs must retain the same complete member set.
            source_members=defaultdict(set)
            for row in _rows(source,"archive_package_members"):
                source_members[row[0]].add((_mapped(row[1],vmap),*row[2:]))
            for pid,mapped in pmap.items():
                members={r[1:] for r in union.rows.get("archive_package_members",()) if r[0]==mapped}
                if members!=source_members[pid]:
                    raise MergeConflict("Archive package member sets differ; review package evidence.")
            from ..library.logical_game_merge_recovery import _check
            _check(db)
            _catalog(db)
            union.verify()
            db.commit()
        except BaseException:
            db.rollback()
            raise
    _library(staged_path)
    return gmap,vmap


def merge_artwork(source, target, staged, gmap, vmap):
    src=source.artwork_directory()/_FILENAME
    old=target.artwork_directory()/_FILENAME
    out=staged.artwork_directory()/_FILENAME
    if old.exists() or old.is_symlink():
        _artwork(old,target.layout_id)
        _copy_exact(old,out)
    if not (src.exists() or src.is_symlink()):
        return
    _artwork(src,source.layout_id)
    if not out.exists():
        with out.open("xb"):
            pass
        with closing(sqlite3.connect(out)) as db:
            db.executescript(_STORE_SCHEMA)
            db.execute(f"PRAGMA application_id={_APP_ID}")
            db.execute("PRAGMA user_version=1")
            db.execute("INSERT INTO store_identity VALUES (1,?,?)",(target.layout_id,target.layout_id))
            db.commit()
    with closing(sqlite3.connect(src.as_uri()+"?mode=ro&immutable=1",uri=True)) as source_db, \
         closing(sqlite3.connect(out.as_uri()+"?mode=rw",uri=True)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("BEGIN IMMEDIATE")
        try:
            expected_digests={r[0] for r in db.execute("SELECT digest FROM images")}
            for digest,png in source_db.execute("SELECT digest,png FROM images"):
                if digest in expected_digests:
                    if db.execute("SELECT png FROM images WHERE digest=?",(digest,)).fetchone() != (png,):
                        raise MergeConflict("Conflicting artwork image evidence.")
                else:
                    db.execute("INSERT INTO images VALUES (?,?)",(digest,png))
                    expected_digests.add(digest)
            union=_Union(db, skip={"images"})
            with closing(sqlite3.connect(staged.library_database().as_uri()+"?mode=ro&immutable=1",uri=True)) as catalog:
                identities={vid:(gid,title,platform,edition) for vid,gid,title,platform,edition in catalog.execute(
                    "SELECT v.id,g.id,g.title,v.platform,v.edition FROM game_versions v JOIN games g ON g.id=v.game_id")}
            for row in _rows(source_db,"assignments"):
                vid,rev,gid,*evidence=row
                mapped=(_mapped(vid,vmap),rev,_mapped(gid,gmap),*evidence)
                identity=identities.get(mapped[0])
                if mapped!=row and identity!=(mapped[2],*evidence[:3]):
                    raise MergeConflict("Historical artwork identity needs review before deduplicating a game.")
                if vid not in vmap and identity is not None:
                    raise MergeConflict("Retired source artwork identity collides with a live console version.")
                union.add("assignments",mapped)
            _validate_content(db)
            union.verify()
            if {r[0] for r in db.execute("SELECT digest FROM images")} != expected_digests:
                raise MergeConflict("Staged artwork differs from its additive image projection.")
            db.commit()
        except BaseException:
            db.rollback()
            raise
    _artwork(out,target.layout_id)
