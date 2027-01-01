"""Personal logical-game grouping, distinct from audited source packages."""
from .editor_storage import _sql_key
import sqlite3

TABLE_SQL = {
    "gam_user_collections": """CREATE TABLE gam_user_collections (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        name_key TEXT NOT NULL UNIQUE
    )""",
    "gam_user_collection_members": """CREATE TABLE gam_user_collection_members (
        collection_id TEXT NOT NULL REFERENCES gam_user_collections(id) ON DELETE RESTRICT,
        game_id TEXT NOT NULL REFERENCES games(id) ON DELETE RESTRICT,
        PRIMARY KEY(collection_id,game_id)
    )""",
}

def name_key(name):
    return " ".join(name.casefold().split())

def validate_schema(db):
    found = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='table' AND name IN (?,?)",
                            tuple(TABLE_SQL)))
    if not found:
        return False
    if set(found) != set(TABLE_SQL) or any(_sql_key(found[n]) != _sql_key(sql) for n,sql in TABLE_SQL.items()):
        raise ValueError("Unrecognized personal collection schema")
    for cid,name,key in db.execute("SELECT id,name,name_key FROM gam_user_collections"):
        if not isinstance(cid,str) or not cid or not isinstance(name,str) or not name.strip() or key != name_key(name):
            raise ValueError("Invalid personal collection identity")
    return True

def create_schema(db):
    if validate_schema(db):
        return
    if not db.in_transaction:
        raise RuntimeError("Personal collections require a confirmed transaction")
    for sql in TABLE_SQL.values():
        db.execute(sql)

def memberships(db, *, game_id=None):
    if not validate_schema(db):
        return ()
    where=" WHERE m.game_id=?" if game_id is not None else ""
    return tuple(db.execute("""SELECT m.game_id,c.id,c.name
        FROM gam_user_collection_members m JOIN gam_user_collections c ON c.id=m.collection_id
        """+where+" ORDER BY c.name COLLATE NOCASE,c.id",(game_id,) if game_id is not None else ()))

def list_collections(db):
    if not validate_schema(db):
        return ()
    return tuple(db.execute("SELECT id,name FROM gam_user_collections ORDER BY name COLLATE NOCASE,id"))

def read_personal_tree(path):
    from contextlib import closing
    from pathlib import Path
    path=Path(path).resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro",uri=True)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        groups=[]
        for cid,name in list_collections(db):
            children=[{"game_id":gid,"title":title,"platform":platform or "",
                       "original_status":"Personal membership","source_row":None,"personal":True}
                      for gid,title,platform in db.execute("""
                SELECT g.id,g.title,v.platform FROM gam_user_collection_members m
                JOIN games g ON g.id=m.game_id
                LEFT JOIN game_versions v ON v.game_id=g.id AND v.is_preferred=1
                WHERE m.collection_id=? ORDER BY g.title COLLATE NOCASE,g.id
                """,(cid,))]
            groups.append({"id":cid,"name":name,"platform":"All",
                           "evidence":"personal collection","storage_relationship":"No shared archive implied",
                           "children":children,"personal":True})
        return tuple(groups)
