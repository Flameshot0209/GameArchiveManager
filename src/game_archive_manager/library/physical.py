"""Independent physical game collection module."""

from contextlib import closing
from pathlib import Path
import sqlite3


class PhysicalCollection:
    """Track the current owner and number of physical copies."""

    def __init__(self, database_path):
        self.path = Path(database_path)

    def _connect(self):
        if not self.path.is_file():
            raise FileNotFoundError(
                "Initialize the Master Library database first."
            )

        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def initialize(self):
        """Install this module's table without changing existing tables."""
        with closing(self._connect()) as connection:
            with connection:
                exists = connection.execute("""
                    SELECT 1 FROM sqlite_master
                    WHERE type = 'table'
                    AND name = 'game_versions'
                """).fetchone()

                if exists is None:
                    raise RuntimeError(
                        "Master Library database is not initialized."
                    )

                connection.execute("""
                    CREATE TABLE IF NOT EXISTS physical_copies (
                        version_id TEXT NOT NULL,
                        owner TEXT NOT NULL COLLATE NOCASE,
                        quantity INTEGER NOT NULL
                            CHECK (quantity > 0),

                        PRIMARY KEY (version_id, owner),

                        FOREIGN KEY (version_id)
                            REFERENCES game_versions(id)
                            ON DELETE CASCADE
                    )
                """)

    def set_copies(self, version_id, owner, quantity):
        """Set an owner's exact number of copies for one version.

        A quantity of zero removes that ownership entry.
        This does not store borrowing or lending history.
        """
        if not isinstance(version_id, str) or not version_id.strip():
            raise ValueError("A valid game version is required.")

        if not isinstance(owner, str) or not owner.strip():
            raise ValueError("Owner cannot be empty.")

        if type(quantity) is not int or quantity < 0:
            raise ValueError(
                "Quantity must be a nonnegative whole number."
            )

        owner = owner.strip()

        with closing(self._connect()) as connection:
            with connection:
                exists = connection.execute("""
                    SELECT 1 FROM game_versions
                    WHERE id = ?
                """, (version_id,)).fetchone()

                if exists is None:
                    raise ValueError("Game version does not exist.")

                if quantity == 0:
                    connection.execute("""
                        DELETE FROM physical_copies
                        WHERE version_id = ? AND owner = ?
                    """, (version_id, owner))
                else:
                    connection.execute("""
                        INSERT INTO physical_copies
                            (version_id, owner, quantity)
                        VALUES (?, ?, ?)
                        ON CONFLICT(version_id, owner)
                        DO UPDATE SET quantity = excluded.quantity
                    """, (version_id, owner, quantity))

    def list_copies(self, version_id):
        """Return physical holdings for one specific game version."""
        with closing(self._connect()) as connection:
            rows = connection.execute("""
                SELECT owner, quantity
                FROM physical_copies
                WHERE version_id = ?
                ORDER BY owner COLLATE NOCASE
            """, (version_id,)).fetchall()

            return [dict(row) for row in rows]

    def total_copies(self, version_id):
        """Count all physical copies of one game version."""
        with closing(self._connect()) as connection:
            result = connection.execute("""
                SELECT COALESCE(SUM(quantity), 0)
                FROM physical_copies
                WHERE version_id = ?
            """, (version_id,)).fetchone()

            return result[0]

    def list_collection(self):
        """Return the full physical collection without merging games."""
        with closing(self._connect()) as connection:
            rows = connection.execute("""
                SELECT
                    g.id AS game_id,
                    g.title,
                    v.id AS version_id,
                    v.platform,
                    v.edition,
                    p.owner,
                    p.quantity
                FROM physical_copies AS p
                JOIN game_versions AS v ON v.id = p.version_id
                JOIN games AS g ON g.id = v.game_id
                ORDER BY
                    g.title COLLATE NOCASE,
                    v.platform COLLATE NOCASE,
                    p.owner COLLATE NOCASE
            """).fetchall()

            return [dict(row) for row in rows]