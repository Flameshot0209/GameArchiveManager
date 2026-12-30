"""Read-only SQLite -> MasterLibraryGrid data adapter.

One result row per logical game, with all console versions nested beneath it.
No GUI objects, disk scans, hashing, database writes or implicit initialization.
Existing SQLite tables and the grid widget remain unchanged.
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3


class LibraryGridAdapter:
    """Load an existing Master Library into the grid's public input format."""

    def __init__(self, database_path):
        self.database_path = Path(database_path)

    @staticmethod
    def _table_columns(db, tables: set[str], name: str, required: set[str], *, optional=False):
        if name not in tables:
            if optional:
                return False
            raise RuntimeError(f"Required Master Library table is missing: {name}")
        # Table names are hardcoded by this module, not influenced by data.
        columns = {row[1] for row in db.execute(f'PRAGMA table_info("{name}")')}
        if not required.issubset(columns):
            raise RuntimeError(f"Incompatible Master Library table: {name}")
        return True

    def load(self, *, game_id=None, version_id=None) -> list[dict]:
        """Return an independent, consistent, read-only snapshot for set_library().

        A Verified record is historical: this method deliberately never probes
        archive file paths or downgrades records when external drives are offline.
        """
        path = self.database_path.expanduser().resolve(strict=True)
        if not path.is_file():
            raise ValueError("The Master Library database must be a regular file.")

        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only = ON")
            db.execute("BEGIN")
            if db.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise RuntimeError("This view requires a Master Library schema v1 database.")

            tables = {
                row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            self._table_columns(db, tables, "games", {"id", "title"})
            self._table_columns(
                db, tables, "game_versions",
                {"id", "game_id", "platform", "edition", "is_preferred"},
            )
            has_physical = self._table_columns(
                db, tables, "physical_copies",
                {"version_id", "owner", "quantity"}, optional=True,
            )
            has_digital = self._table_columns(
                db, tables, "digital_records",
                {"version_id", "origin", "file_path", "size_bytes", "sha256",
                 "verified_at", "archived_at", "hash_matched"}, optional=True,
            )

            if game_id is not None and version_id is not None:
                raise ValueError("Choose one exact library identity")
            if version_id is not None:
                owner=db.execute("SELECT game_id FROM game_versions WHERE id=?", (version_id,)).fetchone()
                if owner is None:
                    return []
                game_id=owner[0]
            where_game = " WHERE id=?" if game_id is not None else ""
            where_version = " WHERE game_id=?" if game_id is not None else ""
            where_related = (" WHERE version_id IN (SELECT id FROM game_versions WHERE game_id=?)"
                             if game_id is not None else "")
            params=(game_id,) if game_id is not None else ()
            games = [dict(row) for row in db.execute(
                "SELECT id, title FROM games"+where_game+" ORDER BY title COLLATE NOCASE, id", params
            )]
            versions = [dict(row) for row in db.execute("SELECT id,game_id,platform,edition,is_preferred FROM game_versions"+where_version+" ORDER BY game_id,is_preferred DESC,platform COLLATE NOCASE,id",params)]
            physical = [dict(row) for row in db.execute("SELECT version_id,owner,quantity FROM physical_copies"+where_related+" ORDER BY version_id,owner COLLATE NOCASE",params)] if has_physical else []
            digital = [dict(row) for row in db.execute("SELECT version_id,origin,file_path,size_bytes,sha256,verified_at,archived_at,hash_matched FROM digital_records"+where_related,params)] if has_digital else []
            from .library_filters import collection_memberships
            collections = collection_memberships(db,game_id=game_id)
            db.rollback()

        by_game = {game["id"]: [] for game in games}
        counts = {}
        owners = {}
        for row in physical:
            qty = row["quantity"]
            if not isinstance(qty, int) or isinstance(qty, bool) or qty <= 0:
                raise RuntimeError("Invalid physical copy quantity in database.")
            key = row["version_id"]
            counts[key] = counts.get(key, 0) + qty
            owners.setdefault(key, []).append({"owner": row["owner"], "quantity": qty})

        by_digital = {row["version_id"]: row for row in digital}
        for version in versions:
            d = by_digital.get(version["id"])
            origin = None if d is None else d["origin"]
            if origin not in (None, "imported", "application"):
                raise RuntimeError("Unrecognized archive verification origin.")
            record = {
                "id": version["id"],
                "platform": version["platform"],
                "edition": version["edition"],
                "is_preferred": bool(version["is_preferred"]),
                "verified": d is not None,
                # The existing grid's tooltip contract uses 'import' (not 'imported').
                "origin": "import" if origin == "imported" else origin,
                "physical_copies": counts.get(version["id"], 0),
                "physical_owners": owners.get(version["id"], []),
                "file_path": d["file_path"] if d else None,
                "size_bytes": d["size_bytes"] if d else None,
                "sha256": d["sha256"] if d else None,
                "verified_at": d["verified_at"] if d else None,
                "archived_at": d["archived_at"] if d else None,
                "hash_matched": d["hash_matched"] if d else None,
            }
            if version["game_id"] not in by_game:
                raise RuntimeError("Orphaned console version encountered.")
            by_game[version["game_id"]].append(record)

        result = []
        for game in games:
            game_versions = by_game[game["id"]]
            preferred = next((v["platform"] for v in game_versions if v["is_preferred"]), "")
            result.append({
                "id": game["id"],
                "title": game["title"],
                "preferred_platform": preferred,
                "versions": game_versions,
                **({"collections": collections[game["id"]]} if game["id"] in collections else {}),
            })
        return result
