"""Read-only, single-transaction preservation details for an exact library selection.

Archive paths and hashes are stored historical evidence, never probed here.
Optional modules are distinguished from empty records. No schema initialization.
"""
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
import sqlite3

from .grid_adapter import LibraryGridAdapter
from .title_aliases import read_aliases


@dataclass(frozen=True)
class LibraryPreservationDetails:
    game_id: str
    selected_version_id: str | None
    title: str
    overview: str
    history: str


def _value(value):
    return "Not recorded" if value is None or value == "" else str(value)


def _origin(origin):
    if origin == "imported":
        return "Imported Verified — spreadsheet assertion, not file verification"
    if origin == "application":
        return "Application Verified — historical file check, current availability unknown"
    raise ValueError("Unrecognized archive verification origin.")


def _hash_match(value):
    if value is None:
        return "No independent hash comparison recorded"
    if value == 1:
        return "Matched expected hash at recorded check"
    if value == 0:
        return "Expected hash did not match"
    raise ValueError("Invalid stored hash comparison.")


def _digital_lines(row):
    return [
        _origin(row["origin"]),
        f"Recorded path: {_value(row['file_path'])}",
        f"Recorded size (bytes): {_value(row['size_bytes'])}",
        f"Recorded SHA-256: {_value(row['sha256'])}",
        f"Hash comparison: {_hash_match(row['hash_matched'])}",
    ]


def read_library_preservation_details(database_path, game_id, version_id=None):
    if not isinstance(game_id, str) or not game_id.strip():
        raise ValueError("A valid logical game ID is required.")
    if version_id is not None and (not isinstance(version_id, str) or not version_id.strip()):
        raise ValueError("A valid console version ID is required.")
    path = Path(database_path).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("An existing library database is required.")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=10)) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        if db.execute("PRAGMA user_version").fetchone()[0] != 1:
            raise ValueError("Master Library schema v1 is required.")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        check = LibraryGridAdapter._table_columns
        check(db, tables, "games", {"id", "title"})
        check(db, tables, "game_versions", {"id", "game_id", "platform", "edition", "is_preferred"})
        physical = check(db, tables, "physical_copies", {"version_id", "owner", "quantity"}, optional=True)
        digital = check(db, tables, "digital_records", {"version_id", "origin", "file_path",
                        "size_bytes", "sha256", "verified_at", "archived_at", "hash_matched"}, optional=True)
        events = check(db, tables, "digital_events", {"event_id", "version_id", "origin", "recorded_at",
                       "file_path", "size_bytes", "sha256", "hash_matched"}, optional=True)
        from .existing_archive import _table as archive_location_table
        locations = archive_location_table(db) if digital else False
        game = db.execute("SELECT title FROM games WHERE id=?", (game_id,)).fetchone()
        if game is None:
            raise ValueError("The selected game no longer exists. Refresh the library.")
        aliases = [(name, scope) for gid, name, scope in read_aliases(db) if gid == game_id]
        db.row_factory = sqlite3.Row
        versions = db.execute(
            "SELECT id,platform,edition,is_preferred FROM game_versions WHERE game_id=? "
            "ORDER BY is_preferred DESC,platform COLLATE NOCASE,id", (game_id,)).fetchall()
        if version_id is not None:
            if not any(v["id"] == version_id for v in versions):
                raise ValueError("The selected version no longer belongs to this game. Refresh the library.")
            versions = sorted(versions, key=lambda v: v["id"] != version_id)
        overview = [
            "MASTER LIBRARY — READ-ONLY DATABASE SNAPSHOT",
            "Stored records only. No file existence, availability or integrity checks performed.",
            "", f"Title: {game[0]}", f"Stable game ID: {game_id}",
            f"Selected version: {version_id or 'All versions'}",
            f"Console versions: {len(versions)}", "", "Accepted title aliases:",
        ]
        overview.extend([f"  {name} [{scope or 'all consoles'}]" for name, scope in aliases] or ["  None recorded"])
        history = [
            "DIGITAL VERIFICATION HISTORY — READ-ONLY",
            "Historical database events only, not current archive availability or a complete editor audit.",
            f"Game ID: {game_id}", "",
        ]
        if not versions:
            overview.append("No console versions recorded.")
            history.append("No console versions recorded.")
        for v in versions:
            vid = v["id"]
            heading = f"{v['platform']} — {_value(v['edition'])} [version ID: {vid}]"
            overview.extend(["", heading, "Saved preferred: " + ("Yes" if v["is_preferred"] else "No")])
            if physical:
                holdings = db.execute("SELECT owner,quantity FROM physical_copies WHERE version_id=? "
                                      "ORDER BY owner COLLATE NOCASE", (vid,)).fetchall()
                if any(type(h["quantity"]) is not int or h["quantity"] <= 0 for h in holdings):
                    raise ValueError("Invalid recorded physical copy quantity.")
                overview.append(f"Recorded physical copies: {sum(h['quantity'] for h in holdings)}")
                overview.extend(f"  {h['owner']}: {h['quantity']}" for h in holdings)
            else:
                overview.append("Physical ownership records unavailable (module not installed).")
            if digital:
                rows = db.execute("SELECT origin,file_path,size_bytes,sha256,verified_at,archived_at,hash_matched "
                                  "FROM digital_records WHERE version_id=?", (vid,)).fetchall()
                if len(rows) > 1:
                    raise ValueError("Multiple current digital records for the selected version.")
                if rows:
                    row = rows[0]
                    overview.extend(_digital_lines(row))
                    if locations:
                        location=db.execute("SELECT * FROM existing_archive_locations WHERE version_id=?",(vid,)).fetchone()
                        if location:
                            overview.extend([
                                f"Remembered volume GUID: {location['volume_id']}",
                                f"Volume-relative path: {location['relative_path']}",
                                f"Reviewed association: {location['reason']}",
                                f"Independent expected SHA-256: {_value(location['expected_sha256'])}",
                                "Historical location evidence; use Existing Archives > Saved Locations to recheck."
                            ])
                    overview.extend([f"Verified at: {_value(row['verified_at'])}",
                                     f"Archived at: {_value(row['archived_at'])}"])
                else:
                    overview.append("No digital verification record; actual file status unknown.")
            else:
                overview.append("Digital verification records unavailable (module not installed).")
            history.extend(["", heading])
            if not events:
                history.append("Digital event history unavailable (module not installed).")
                continue
            rows = db.execute("SELECT event_id,origin,recorded_at,file_path,size_bytes,sha256,hash_matched "
                              "FROM digital_events WHERE version_id=? ORDER BY event_id", (vid,)).fetchall()
            if not rows:
                history.append("No verification events recorded.")
            for row in rows:
                history.extend([f"Event {row['event_id']} — {_value(row['recorded_at'])}",
                                *_digital_lines(row), ""])
        db.rollback()
    return LibraryPreservationDetails(game_id, version_id, game[0],
                                      "\n".join(overview), "\n".join(history))
