"""Digital game archives, independently recorded per console version."""

from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
import sqlite3
import json


class DigitalArchive:
    """Persist imported verification or evidence from checking a file."""

    def __init__(self, database_path):
        self.path = Path(database_path)

    def _connect(self):
        if not self.path.is_file():
            raise FileNotFoundError("Initialize the Master Library database first.")
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @staticmethod
    def _now():
        return datetime.now(timezone.utc).isoformat(timespec="seconds")

    @staticmethod
    def _check_version(connection, version_id):
        if not isinstance(version_id, str) or not version_id.strip():
            raise ValueError("A game version ID is required.")
        if connection.execute(
            "SELECT 1 FROM game_versions WHERE id = ?", (version_id,)
        ).fetchone() is None:
            raise ValueError("Game version does not exist.")

    def initialize(self):
        """Add digital records and their audit trail, leaving other tables alone."""
        with closing(self._connect()) as connection:
            if connection.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise RuntimeError("An initialized Master Library v1 is required.")
            if connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='game_versions'"
            ).fetchone() is None:
                raise RuntimeError("Master Library tables are missing.")
            with connection:
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS digital_records (
                        version_id TEXT PRIMARY KEY,
                        origin TEXT NOT NULL CHECK(origin IN ('imported', 'application')),
                        file_path TEXT,
                        size_bytes INTEGER,
                        sha256 TEXT,
                        verified_at TEXT,
                        archived_at TEXT,
                        hash_matched INTEGER CHECK(hash_matched IN (0, 1)),
                        FOREIGN KEY(version_id) REFERENCES game_versions(id),
                        CHECK (
                            (origin = 'imported' AND file_path IS NULL
                             AND size_bytes IS NULL AND sha256 IS NULL
                             AND verified_at IS NULL AND archived_at IS NULL
                             AND hash_matched IS NULL)
                            OR
                            (origin = 'application' AND file_path IS NOT NULL
                             AND size_bytes > 0 AND sha256 IS NOT NULL
                             AND verified_at IS NOT NULL)
                        )
                    )
                """)
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS digital_events (
                        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        version_id TEXT NOT NULL,
                        origin TEXT NOT NULL CHECK(origin IN ('imported', 'application')),
                        recorded_at TEXT NOT NULL,
                        file_path TEXT,
                        size_bytes INTEGER,
                        sha256 TEXT,
                        hash_matched INTEGER,
                        FOREIGN KEY(version_id) REFERENCES game_versions(id)
                    )
                """)

    def mark_imported_verified(self, version_id):
        """Trust a legacy Verified marker without fabricating file evidence."""
        with closing(self._connect()) as connection:
            with connection:
                self._check_version(connection, version_id)
                existing = connection.execute(
                    "SELECT origin FROM digital_records WHERE version_id = ?", (version_id,)
                ).fetchone()
                if existing is not None:
                    return False
                connection.execute(
                    "INSERT INTO digital_records(version_id, origin) VALUES (?, 'imported')",
                    (version_id,),
                )
                connection.execute("""
                    INSERT INTO digital_events(version_id, origin, recorded_at)
                    VALUES (?, 'imported', ?)
                """, (version_id, self._now()))
                return True

    def verify_file(self, version_id, file_path, expected_sha256=None, *, acquisition=False, acquisition_identity=None, relocate_from=None):
        """Hash an existing file and record the result; never alter the file.

        Without an independent expected hash this establishes readability and
        a recorded SHA-256, not authenticity of a particular game release.
        """
        if expected_sha256 is not None:
            if (not isinstance(expected_sha256, str)
                    or len(expected_sha256) != 64
                    or any(c not in '0123456789abcdefABCDEF' for c in expected_sha256)):
                raise ValueError("Expected SHA-256 must contain 64 hexadecimal characters.")
            expected_sha256 = expected_sha256.lower()

        # Check the library ID before expending time reading a potentially huge file.
        with closing(self._connect()) as connection:
            self._check_version(connection, version_id)

        path = Path(file_path).resolve(strict=True)
        if not path.is_file():
            raise ValueError("Verification requires an existing regular file.")

        digest = sha256()
        with path.open('rb') as stream:
            before = path.stat()
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
            after = path.stat()

        if before.st_size <= 0:
            raise ValueError("An empty file cannot be marked verified.")
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise RuntimeError("File changed during verification; no record was saved.")

        actual_sha256 = digest.hexdigest()
        if expected_sha256 is not None and not compare_digest(actual_sha256, expected_sha256):
            raise ValueError("SHA-256 does not match the expected value; no record was saved.")

        checked_at = self._now()
        # Acquisition checks continuity against its extracted-byte receipt,
        # not authenticity against an independent game-release reference.
        hash_matched = 1 if expected_sha256 is not None and not acquisition else None
        with closing(self._connect()) as connection:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                self._check_version(connection, version_id)
                if connection.execute("SELECT 1 FROM sqlite_master WHERE name='existing_archive_locations' AND type='table'").fetchone() and connection.execute(
                        "SELECT 1 FROM existing_archive_locations WHERE version_id=?",(version_id,)).fetchone():
                    raise ValueError("Use saved archive recheck; an existing association cannot be replaced.")
                if self._manifest_table(connection) and connection.execute(
                        "SELECT 1 FROM digital_file_manifests WHERE version_id=?", (version_id,)).fetchone():
                    raise ValueError("Single-file verification cannot replace a verified directory manifest.")
                if acquisition:
                    if acquisition_identity is not None:
                        identity = connection.execute(
                            "SELECT g.title,v.platform,COALESCE(v.edition,''),v.is_preferred "
                            "FROM game_versions v JOIN games g ON g.id=v.game_id WHERE v.id=?",
                            (version_id,)).fetchone()
                        if tuple(identity) != (*acquisition_identity, 1):
                            raise ValueError("Acquisition version identity or preference changed.")
                    existing = connection.execute(
                        "SELECT * FROM digital_records WHERE version_id=?", (version_id,)
                    ).fetchone()
                    if existing is not None:
                        if (existing["origin"] == "application"
                                and existing["file_path"] == str(path)
                                and existing["size_bytes"] == before.st_size
                                and existing["sha256"] == actual_sha256):
                            # Retry after a crash must not add another audit event.
                            return {"status": "Verified", **dict(existing)}
                        if (relocate_from is not None and existing["origin"] == "application"
                                and existing["file_path"] == str(relocate_from)
                                and existing["size_bytes"] == before.st_size
                                and existing["sha256"] == actual_sha256
                                and expected_sha256 is not None):
                            # A separately verified relocation changes only the
                            # remembered path, not the original verification.
                            connection.execute("UPDATE digital_records SET file_path=? WHERE version_id=?",
                                               (str(path), version_id))
                            connection.execute("""
                                INSERT INTO digital_events(version_id, origin, recorded_at,
                                      file_path, size_bytes, sha256, hash_matched)
                                VALUES (?, 'application', ?, ?, ?, ?, NULL)
                            """, (version_id, checked_at, str(path), before.st_size, actual_sha256))
                            return {"status": "Verified", **dict(existing), "file_path": str(path)}
                        raise ValueError("Acquisition may not replace an existing archive record.")
                connection.execute("""
                    INSERT INTO digital_records
                        (version_id, origin, file_path, size_bytes, sha256,
                         verified_at, hash_matched)
                    VALUES (?, 'application', ?, ?, ?, ?, ?)
                    ON CONFLICT(version_id) DO UPDATE SET
                        origin=excluded.origin,
                        file_path=excluded.file_path,
                        size_bytes=excluded.size_bytes,
                        sha256=excluded.sha256,
                        verified_at=excluded.verified_at,
                        hash_matched=excluded.hash_matched
                """, (version_id, str(path), before.st_size, actual_sha256,
                      checked_at, hash_matched))
                connection.execute("""
                    INSERT INTO digital_events
                        (version_id, origin, recorded_at, file_path,
                         size_bytes, sha256, hash_matched)
                    VALUES (?, 'application', ?, ?, ?, ?, ?)
                """, (version_id, checked_at, str(path), before.st_size,
                      actual_sha256, hash_matched))
        return self.get_record(version_id)

    @staticmethod
    def _manifest_table(connection, *, create=False):
        table = connection.execute(
            "SELECT type FROM sqlite_master WHERE name='digital_file_manifests' COLLATE NOCASE"
        ).fetchone()
        if table is None and not create:
            return False
        if table is None:
            connection.execute("""
                CREATE TABLE digital_file_manifests (
                    version_id TEXT PRIMARY KEY REFERENCES digital_records(version_id) ON DELETE CASCADE,
                    manifest_json TEXT NOT NULL,
                    manifest_sha256 TEXT NOT NULL
                )
            """)
        elif table[0] != "table":
            raise ValueError("Invalid digital manifest storage.")
        fields = [(row[1], row[2], row[3], row[5])
                  for row in connection.execute("PRAGMA table_info(digital_file_manifests)")]
        foreign = [(row[2], row[3], row[4], row[6])
                   for row in connection.execute("PRAGMA foreign_key_list(digital_file_manifests)")]
        if (fields != [("version_id", "TEXT", 0, 1), ("manifest_json", "TEXT", 1, 0),
                       ("manifest_sha256", "TEXT", 1, 0)]
                or foreign != [("digital_records", "version_id", "version_id", "CASCADE")]):
            raise ValueError("Unexpected digital manifest schema.")
        return True

    def get_manifest(self, version_id):
        """Return committed directory evidence, or None for legacy/single-file records."""
        with closing(self._connect()) as connection:
            if not self._manifest_table(connection):
                return None
            row = connection.execute(
                "SELECT manifest_json FROM digital_file_manifests WHERE version_id=?", (version_id,)
            ).fetchone()
            return json.loads(row[0]) if row else None

    def register_manifest(self, version_id, directory, evidence, *,
                          acquisition_identity=None, relocate_from=None):
        """Verify an exact multi-file payload, then atomically record its manifest.

        This records extracted-byte continuity, not an independent release hash.
        Existing archive evidence is never replaced; identical recovery is idempotent.
        """
        from .archive_manifest import verify_manifest
        from .pipeline_archive import _check_path
        with closing(self._connect()) as connection:
            self._check_version(connection, version_id)
        path = _check_path(Path(directory)).resolve(strict=True)
        verify_manifest(path, evidence)
        serialized = json.dumps(evidence, sort_keys=True, ensure_ascii=True, separators=(",", ":"))
        digest, size = evidence["sha256"], evidence["size"]
        checked_at = self._now()
        with closing(self._connect()) as connection:
            with connection:
                connection.execute("BEGIN IMMEDIATE")
                self._check_version(connection, version_id)
                if acquisition_identity is not None:
                    identity = connection.execute(
                        "SELECT g.title,v.platform,COALESCE(v.edition,''),v.is_preferred "
                        "FROM game_versions v JOIN games g ON g.id=v.game_id WHERE v.id=?",
                        (version_id,)).fetchone()
                    if tuple(identity) != (*acquisition_identity, 1):
                        raise ValueError("Acquisition version identity or preference changed.")
                self._manifest_table(connection, create=True)
                existing = connection.execute(
                    "SELECT * FROM digital_records WHERE version_id=?", (version_id,)
                ).fetchone()
                previous = connection.execute(
                    "SELECT manifest_json, manifest_sha256 FROM digital_file_manifests WHERE version_id=?",
                    (version_id,)).fetchone()
                if existing is not None:
                    if (existing["origin"] != "application" or existing["size_bytes"] != size
                            or existing["sha256"] != digest or previous is None
                            or tuple(previous) != (serialized, digest)):
                        raise ValueError("Acquisition may not replace an existing archive record.")
                    if existing["file_path"] == str(path):
                        return {"status": "Verified", **dict(existing)}
                    if relocate_from is None or existing["file_path"] != str(relocate_from):
                        raise ValueError("Acquisition may not replace an existing archive path.")
                    connection.execute("UPDATE digital_records SET file_path=? WHERE version_id=?",
                                       (str(path), version_id))
                else:
                    if previous is not None:
                        raise ValueError("Orphaned digital manifest; review required.")
                    connection.execute("""
                        INSERT INTO digital_records(version_id,origin,file_path,size_bytes,sha256,
                                                    verified_at,hash_matched)
                        VALUES (?,'application',?,?,?,?,NULL)
                    """, (version_id, str(path), size, digest, checked_at))
                    connection.execute("""
                        INSERT INTO digital_file_manifests(version_id,manifest_json,manifest_sha256)
                        VALUES (?,?,?)
                    """, (version_id, serialized, digest))
                connection.execute("""
                    INSERT INTO digital_events(version_id,origin,recorded_at,file_path,size_bytes,
                                               sha256,hash_matched)
                    VALUES (?,'application',?,?,?,?,NULL)
                """, (version_id, checked_at, str(path), size, digest))
        return self.get_record(version_id)

    def get_record(self, version_id):
        """Offline drives do not change the historical Verified status."""
        with closing(self._connect()) as connection:
            row = connection.execute("""
                SELECT version_id, 'Verified' AS status, origin, file_path,
                       size_bytes, sha256, verified_at, archived_at, hash_matched
                FROM digital_records WHERE version_id = ?
            """, (version_id,)).fetchone()
            return dict(row) if row is not None else None

    def storage_totals(self):
        """Recorded storage, not a drive scan: one count per distinct physical path."""
        import os
        unique={}
        records=0
        with closing(self._connect()) as connection:
            for row in connection.execute("SELECT file_path,size_bytes,sha256 FROM digital_records WHERE origin='application'"):
                key=os.path.normcase(os.path.normpath(row["file_path"]))
                pair=(row["size_bytes"],row["sha256"])
                if key in unique and unique[key]!=pair:
                    raise ValueError("Conflicting registered evidence for a shared archive path")
                unique[key]=pair
                records+=1
        return {"artifacts":len(unique),"versions":records,"bytes":sum(size for size,_ in unique.values())}

    def list_verified(self):
        with closing(self._connect()) as connection:
            rows = connection.execute("""
                SELECT g.id AS game_id, g.title, v.platform, v.edition,
                       d.version_id, d.origin, d.file_path, d.size_bytes,
                       d.sha256, d.verified_at, d.archived_at, d.hash_matched
                FROM digital_records AS d
                JOIN game_versions AS v ON v.id = d.version_id
                JOIN games AS g ON g.id = v.game_id
                ORDER BY g.title COLLATE NOCASE, v.platform COLLATE NOCASE
            """).fetchall()
            return [dict(row) for row in rows]

    def history(self, version_id):
        with closing(self._connect()) as connection:
            rows = connection.execute("""
                SELECT event_id, origin, recorded_at, file_path,
                       size_bytes, sha256, hash_matched
                FROM digital_events WHERE version_id = ?
                ORDER BY event_id
            """, (version_id,)).fetchall()
            return [dict(row) for row in rows]
