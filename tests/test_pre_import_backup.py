"""Independent, temporary-database tests for the one-backup policy."""

from contextlib import closing
from pathlib import Path
import sqlite3

import pytest

from game_archive_manager.library.pre_import_backup import (
    BACKUP_FILENAME,
    PreImportBackup,
)


def seed_database(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("PRAGMA foreign_keys = ON")
        db.executescript("""
            CREATE TABLE games (id TEXT PRIMARY KEY, title TEXT NOT NULL);
            CREATE TABLE game_versions (
                id TEXT PRIMARY KEY,
                game_id TEXT NOT NULL REFERENCES games(id),
                platform TEXT NOT NULL
            );
            CREATE TABLE physical_copies (
                version_id TEXT REFERENCES game_versions(id),
                owner TEXT NOT NULL,
                quantity INTEGER NOT NULL
            );
            CREATE TABLE digital_archive (
                version_id TEXT REFERENCES game_versions(id),
                origin TEXT NOT NULL
            );
            PRAGMA user_version = 1;
        """)
        db.execute("INSERT INTO games VALUES ('g1','Example Game')")
        db.execute("INSERT INTO game_versions VALUES ('v1','g1','PS2')")
        db.execute("INSERT INTO physical_copies VALUES ('v1','Papi',2)")
        db.execute("INSERT INTO digital_archive VALUES ('v1','imported')")
    return path


@pytest.fixture
def backup_manager(tmp_path):
    source = seed_database(tmp_path / "library.sqlite3")
    return PreImportBackup(source, tmp_path / "backup")


def count_rows(path, table):
    with closing(sqlite3.connect(path)) as db, db:
        return db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]


def test_backup_file_is_created_and_valid(backup_manager):
    saved = backup_manager.create_backup()
    assert saved.is_file()
    assert saved.name == BACKUP_FILENAME
    assert backup_manager.inspect_backup() == (1, (1, 1))


def test_full_database_includes_physical_and_digital_records(backup_manager):
    saved = backup_manager.create_backup()
    assert count_rows(saved, "physical_copies") == 1
    assert count_rows(saved, "digital_archive") == 1


def test_source_is_not_overwritten_or_modified(backup_manager):
    source = backup_manager.database_path
    before = source.read_bytes()
    backup_manager.create_backup()
    assert source.read_bytes() == before


def test_latest_snapshot_replaces_old_without_backup_chain(backup_manager):
    first = backup_manager.create_backup()
    with closing(sqlite3.connect(backup_manager.database_path)) as db, db:
        db.execute("INSERT INTO games VALUES ('g2','Second Game')")
    second = backup_manager.create_backup()
    assert first == second
    assert count_rows(second, "games") == 2
    assert [p.name for p in backup_manager.backup_directory.iterdir()] == [BACKUP_FILENAME]


def test_old_snapshot_preserved_if_source_is_missing(backup_manager):
    previous = backup_manager.create_backup().read_bytes()
    backup_manager.database_path.unlink()
    with pytest.raises(FileNotFoundError):
        backup_manager.create_backup()
    assert backup_manager.backup_path.read_bytes() == previous


def test_old_snapshot_preserved_if_source_corrupt(backup_manager):
    previous = backup_manager.create_backup().read_bytes()
    backup_manager.database_path.write_bytes(b"NOT SQLITE")
    with pytest.raises((ValueError, sqlite3.DatabaseError)):
        backup_manager.create_backup()
    assert backup_manager.backup_path.read_bytes() == previous


def test_old_snapshot_preserved_if_atomic_replace_fails(backup_manager, monkeypatch):
    previous = backup_manager.create_backup().read_bytes()
    with closing(sqlite3.connect(backup_manager.database_path)) as db, db:
        db.execute("INSERT INTO games VALUES ('g2','Second Game')")

    def cannot_publish(*args):
        raise PermissionError("Destination locked")

    monkeypatch.setattr(
        "game_archive_manager.library.pre_import_backup.os.replace",
        cannot_publish,
    )
    with pytest.raises(PermissionError):
        backup_manager.create_backup()
    assert backup_manager.backup_path.read_bytes() == previous
    assert [p.name for p in backup_manager.backup_directory.iterdir()] == [BACKUP_FILENAME]


def test_old_snapshot_preserved_if_staging_validation_fails(backup_manager, monkeypatch):
    previous = backup_manager.create_backup().read_bytes()
    original = PreImportBackup._validate.__func__

    def reject_staged(cls, path):
        if str(path).endswith(".pending"):
            raise ValueError("Simulated staging validation failure")
        return original(cls, path)

    monkeypatch.setattr(PreImportBackup, "_validate", classmethod(reject_staged))
    with pytest.raises(ValueError, match="Simulated"):
        backup_manager.create_backup()
    assert backup_manager.backup_path.read_bytes() == previous
    assert [p.name for p in backup_manager.backup_directory.iterdir()] == [BACKUP_FILENAME]


def test_missing_source_does_not_create_a_database(tmp_path):
    source = tmp_path / "missing.sqlite3"
    manager = PreImportBackup(source, tmp_path / "backups")
    with pytest.raises(FileNotFoundError):
        manager.create_backup()
    assert not source.exists()
    assert not manager.backup_directory.exists()


def test_uninitialized_sqlite_file_is_refused(tmp_path):
    source = tmp_path / "empty.sqlite3"
    with closing(sqlite3.connect(source)) as db, db:
        pass
    manager = PreImportBackup(source, tmp_path / "backup")
    with pytest.raises(ValueError, match="initialized"):
        manager.create_backup()
    assert not manager.backup_path.exists()


def test_backup_path_cannot_be_the_live_database(tmp_path):
    db = tmp_path / BACKUP_FILENAME
    with pytest.raises(ValueError, match="never overwrite"):
        PreImportBackup(db, tmp_path)


def test_foreign_key_violation_is_refused(backup_manager):
    with closing(sqlite3.connect(backup_manager.database_path)) as db, db:
        db.execute("INSERT INTO physical_copies VALUES ('missing','Me',1)")
    with pytest.raises(ValueError, match="broken game relationships"):
        backup_manager.create_backup()
    assert not backup_manager.backup_path.exists()


def test_backup_retains_pre_import_state_after_source_changes(backup_manager):
    snapshot = backup_manager.create_backup()
    with closing(sqlite3.connect(backup_manager.database_path)) as db, db:
        db.execute("DELETE FROM physical_copies")
        db.execute("UPDATE games SET title='Changed' WHERE id='g1'")
    assert count_rows(snapshot, "physical_copies") == 1
    with closing(sqlite3.connect(snapshot)) as db, db:
        assert db.execute("SELECT title FROM games").fetchone()[0] == "Example Game"


def test_inspection_does_not_generate_new_backups(backup_manager):
    backup_manager.create_backup()
    before = backup_manager.backup_path.read_bytes()
    assert backup_manager.inspect_backup() == (1, (1, 1))
    assert backup_manager.backup_path.read_bytes() == before


def test_no_backup_to_inspect_raises(backup_manager):
    with pytest.raises(FileNotFoundError):
        backup_manager.inspect_backup()


def test_wal_mode_source_produces_self_contained_backup(backup_manager):
    # A live SQLite application may enable write-ahead logging later.
    with closing(sqlite3.connect(backup_manager.database_path)) as db, db:
        db.execute("PRAGMA journal_mode = WAL")
        db.execute("INSERT INTO games VALUES ('g2','WAL Game')")

    snapshot = backup_manager.create_backup()
    assert count_rows(snapshot, "games") == 2
    assert backup_manager.inspect_backup() == (1, (1, 2))
