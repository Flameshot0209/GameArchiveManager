"""Single, validated SQLite snapshot taken just before an approved import.

This module DOES NOT import data, restore backups, or run on a schedule.
The future import coordinator must hold its import lock, call create_backup(),
and only start the import after this method succeeds.
"""

from contextlib import closing
import os
from pathlib import Path
import sqlite3
from uuid import uuid4


BACKUP_FILENAME = "master_library.pre_import.sqlite3"
REQUIRED_TABLES = frozenset({"games", "game_versions"})


class PreImportBackup:
    """Keep precisely one validated pre-import Master Library backup."""

    def __init__(self, database_path, backup_directory):
        self.database_path = Path(database_path).expanduser().resolve()
        self.backup_directory = Path(backup_directory).expanduser().resolve()
        self.backup_path = self.backup_directory / BACKUP_FILENAME

        if self.database_path == self.backup_path:
            raise ValueError("A backup must never overwrite the live library.")

    @staticmethod
    def _read_only(path):
        # mode=ro prevents sqlite3 from silently creating a missing database.
        return sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)

    @classmethod
    def _validate(cls, path):
        """Refuse corrupt, incomplete, or foreign SQLite databases."""
        with closing(cls._read_only(path)) as connection:
            integrity = connection.execute("PRAGMA integrity_check").fetchone()
            if integrity is None or integrity[0] != "ok":
                raise ValueError("Database integrity check failed.")

            violations = connection.execute("PRAGMA foreign_key_check").fetchone()
            if violations is not None:
                raise ValueError("Database contains broken game relationships.")

            tables = {
                row[0] for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            if not REQUIRED_TABLES.issubset(tables):
                raise ValueError("Source is not an initialized Master Library.")

            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version < 1:
                raise ValueError("Source has no valid Master Library schema version.")

            counts = tuple(
                connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                for table in sorted(REQUIRED_TABLES)
            )
            return version, counts

    def inspect_backup(self):
        """Validate the latest completed backup, without restoring it."""
        if not self.backup_path.is_file():
            raise FileNotFoundError("No completed pre-import backup exists.")
        return self._validate(self.backup_path)

    def create_backup(self):
        """Atomically replace the previous GOOD snapshot, never the live DB.

        The prior backup remains intact if reading, copying, verification, or
        installation of the replacement fails. Only the fixed backup file is
        retained; temporary staging files are cleaned up on failure.
        """
        if not self.database_path.is_file():
            raise FileNotFoundError("Master Library database does not exist.")

        # Ensure source is a valid initialized library BEFORE touching backup.
        original = self._validate(self.database_path)
        self.backup_directory.mkdir(parents=True, exist_ok=True)

        staged = self.backup_directory / f".pre_import_{uuid4().hex}.pending"
        try:
            with closing(self._read_only(self.database_path)) as source:
                with closing(sqlite3.connect(staged)) as destination:
                    source.backup(destination)

            copied = self._validate(staged)
            if copied != original:
                raise ValueError("Source changed while staging the backup; retry.")

            # Make staged data durable before publishing its filename.
            with staged.open("rb+") as file:
                file.flush()
                os.fsync(file.fileno())

            # Atomic rename on the same volume. Old backup survives failure.
            os.replace(staged, self.backup_path)
            return self.backup_path
        finally:
            staged.unlink(missing_ok=True)
