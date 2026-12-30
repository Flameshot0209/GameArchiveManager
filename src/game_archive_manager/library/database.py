"""Independent SQLite storage for the Master Library."""

from contextlib import closing
from pathlib import Path
import sqlite3
from uuid import uuid4


SCHEMA_VERSION = 1


class LibraryDatabase:
    """Store logical games and their individual console versions."""

    def __init__(self, path):
        self.path = Path(path)

    def _connect(self):
        connection = sqlite3.connect(self.path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    @staticmethod
    def _required(value, label):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{label} cannot be empty")
        return value.strip()

    def initialize(self):
        """Create a new database or validate an existing schema."""
        with closing(self._connect()) as connection:
            version = connection.execute(
                "PRAGMA user_version"
            ).fetchone()[0]

            if version > SCHEMA_VERSION:
                raise RuntimeError(
                    "This database requires a newer application version."
                )

            if version == 0:
                with connection:
                    connection.execute("BEGIN IMMEDIATE")

                    connection.execute("""
                        CREATE TABLE games (
                            id TEXT PRIMARY KEY,
                            title TEXT NOT NULL
                        )
                    """)

                    connection.execute("""
                        CREATE TABLE game_versions (
                            id TEXT PRIMARY KEY,
                            game_id TEXT NOT NULL,
                            platform TEXT NOT NULL,
                            edition TEXT NOT NULL DEFAULT '',
                            is_preferred INTEGER NOT NULL DEFAULT 0
                                CHECK (is_preferred IN (0, 1)),
                            FOREIGN KEY (game_id)
                                REFERENCES games(id)
                                ON DELETE RESTRICT
                        )
                    """)

                    connection.execute("""
                        CREATE UNIQUE INDEX one_preferred_version
                        ON game_versions(game_id)
                        WHERE is_preferred = 1
                    """)

                    connection.execute("PRAGMA user_version = 1")

    def create_game(self, title, platform):
        """Create one game and its initial preferred console version."""
        title = self._required(title, "Game title")
        platform = self._required(platform, "Platform")

        game_id = str(uuid4())
        version_id = str(uuid4())

        with closing(self._connect()) as connection:
            with connection:
                connection.execute(
                    "INSERT INTO games (id, title) VALUES (?, ?)",
                    (game_id, title),
                )

                connection.execute("""
                    INSERT INTO game_versions
                        (id, game_id, platform, is_preferred)
                    VALUES (?, ?, ?, 1)
                """, (version_id, game_id, platform))

        return game_id

    def add_version(self, game_id, platform, edition=""):
        """Add another console version without changing the preferred one."""
        platform = self._required(platform, "Platform")
        version_id = str(uuid4())

        with closing(self._connect()) as connection:
            with connection:
                connection.execute("""
                    INSERT INTO game_versions
                        (id, game_id, platform, edition)
                    VALUES (?, ?, ?, ?)
                """, (version_id, game_id, platform, edition))

        return version_id

    def set_preferred_version(self, game_id, version_id):
        """Switch preferred versions without touching other games."""
        with closing(self._connect()) as connection:
            with connection:
                match = connection.execute("""
                    SELECT id FROM game_versions
                    WHERE id = ? AND game_id = ?
                """, (version_id, game_id)).fetchone()

                if match is None:
                    raise ValueError(
                        "Version does not belong to the selected game."
                    )

                connection.execute("""
                    UPDATE game_versions
                    SET is_preferred = 0
                    WHERE game_id = ?
                """, (game_id,))

                connection.execute("""
                    UPDATE game_versions
                    SET is_preferred = 1
                    WHERE id = ?
                """, (version_id,))

    def list_games(self):
        """Return one row per logical game."""
        with closing(self._connect()) as connection:
            rows = connection.execute("""
                SELECT
                    games.id,
                    games.title,
                    game_versions.platform AS preferred_platform
                FROM games
                LEFT JOIN game_versions
                    ON game_versions.game_id = games.id
                    AND game_versions.is_preferred = 1
                ORDER BY games.title COLLATE NOCASE, games.id
            """).fetchall()

            return [dict(row) for row in rows]

    def list_versions(self, game_id):
        """Return all console versions belonging to one game."""
        with closing(self._connect()) as connection:
            rows = connection.execute("""
                SELECT id, platform, edition, is_preferred
                FROM game_versions
                WHERE game_id = ?
                ORDER BY is_preferred DESC, platform COLLATE NOCASE
            """, (game_id,)).fetchall()

            return [dict(row) for row in rows]