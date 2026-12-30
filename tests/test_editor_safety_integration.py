"""End-to-end editor safety on full, disposable application databases.

These tests deliberately use the public initializers and package importer rather
than the historical editor's reduced SQL fixtures. Only synthetic source/files
under pytest's temporary directory are ever written or hashed.
"""
from __future__ import annotations

from contextlib import closing
import csv
from pathlib import Path
import sqlite3

import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.package_import_coordinator import execute_package_aware_import
from game_archive_manager.library.package_intelligence import HEADINGS
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.transactional_import import ImportDecision


def _rows(path: Path) -> dict[str, tuple[tuple, ...]]:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        names = [row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {
            name: tuple(sorted(db.execute(
                'SELECT * FROM "' + name.replace('"', '""') + '"').fetchall(), key=repr))
            for name in names
        }


def _schema(path: Path) -> tuple[tuple, ...]:
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return tuple(db.execute(
            "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"))


@pytest.fixture
def library(tmp_path):
    database = tmp_path / "library.sqlite3"
    core = LibraryDatabase(database)
    core.initialize()
    physical = PhysicalCollection(database)
    physical.initialize()
    digital = DigitalArchive(database)
    digital.initialize()
    source = tmp_path / "synthetic-source.csv"
    with source.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(HEADINGS)
        writer.writerow(("Synthetic Collection", "PS3", "", "Alpha | Beta", "2", "Yes", "Yes"))
    plan = prepare_import(source)
    choices = (ImportDecision(2, "skip"),)

    def import_again():
        return execute_package_aware_import(
            plan, choices, database_path=database, backup_directory=tmp_path / "backups",
            confirmed=True, approve_packages=True, development_mode=True)

    first = import_again()
    games = {game["title"]: game["id"] for game in core.list_games()}
    alpha, beta = games["Alpha"], games["Beta"]
    alpha_ps3 = core.list_versions(alpha)[0]["id"]
    alpha_ps4 = core.add_version(alpha, "PS4", "GOTY")
    core.set_preferred_version(alpha, alpha_ps4)
    physical.set_copies(alpha_ps3, "Fixture Owner", 2)
    physical.set_copies(alpha_ps4, "Fixture Owner", 1)
    synthetic_payload = tmp_path / "synthetic-content.bin"
    synthetic_payload.write_bytes(b"fixture bytes; this is not a game archive")
    digital.verify_file(alpha_ps3, synthetic_payload)
    return {
        "path": database, "core": core, "physical": physical, "digital": digital,
        "alpha": alpha, "beta": beta, "source": source,
        "editor": LibraryTitleEditor(database, tmp_path / "backups", development_mode=True),
        "import_again": import_again,
        "pre_import_backup": Path(first.games.backup_path),
    }


def test_confirmed_editor_decisions_preserve_all_imported_relationships(library):
    path, editor = library["path"], library["editor"]
    alpha, beta = library["alpha"], library["beta"]
    before = _rows(path)
    immutable = {name: values for name, values in before.items() if name != "games"}
    source_bytes = library["source"].read_bytes()
    import_backup = library["pre_import_backup"].read_bytes()
    preview = editor.preview_rename(alpha, "Alpha Curated")
    assert editor.rename_game(alpha, "Alpha Curated", confirmed=True,
                              expected_state=preview.state_token).changed
    preview = editor.preview_alias(alpha, "Alpha Legacy (PS3 version)", platform="PS3")
    assert editor.add_source_alias(alpha, "Alpha Legacy (PS3 version)", platform="PS3",
                                   confirmed=True, expected_state=preview.state_token).changed
    preview = editor.preview_keep_separate(alpha, beta, reason="Owner confirmed distinct games")
    assert editor.keep_separate(alpha, beta, reason="Owner confirmed distinct games",
                                confirmed=True, expected_state=preview.state_token).changed
    signature = "a" * 64
    preview = editor.preview_review_later((alpha, beta), "similar_title_review", signature,
                                         reason="Check source evidence later")
    assert editor.review_later((alpha, beta), "similar_title_review", signature,
                               reason="Check source evidence later", confirmed=True,
                               expected_state=preview.state_token).changed

    restarted = LibraryTitleEditor(path, editor.backup_directory)
    assert restarted.match_source_title("Alpha Legacy (PS3 version)", "PS3") == alpha
    assert restarted.match_source_title("Alpha Legacy (PS3 version)", "PS4") is None
    assert restarted.separate_pairs() == (tuple(sorted((alpha, beta))),)
    assert any(item.game_ids == tuple(sorted((alpha, beta))) and
               item.evidence_signature == signature and item.reason == "Check source evidence later"
               for item in restarted.deferred())
    after = _rows(path)
    assert {row[0] for row in after["games"]} == {row[0] for row in before["games"]}
    assert {row[0]: row[1] for row in after["games"]} == {alpha: "Alpha Curated", beta: "Beta"}
    assert all(after[name] == values for name, values in immutable.items())
    editor_backup = editor.backup_path.read_bytes()
    result = library["import_again"]()
    assert result.games.backup_path is None
    assert _rows(path) == after
    assert editor.backup_path.read_bytes() == editor_backup
    assert library["pre_import_backup"].read_bytes() == import_backup
    assert library["source"].read_bytes() == source_bytes
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("PRAGMA user_version").fetchone() == (1,)


@pytest.mark.parametrize("operation", ["rename", "alias", "keep_separate", "review_later"])
def test_audit_failure_rolls_back_the_entire_confirmed_operation(library, operation):
    path, editor = library["path"], library["editor"]
    alpha, beta = library["alpha"], library["beta"]
    editor.add_source_alias(alpha, "Seed Alias", platform="PS3", confirmed=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute("""CREATE TRIGGER reject_editor_audit BEFORE INSERT ON gam_editor_audit
                      BEGIN SELECT RAISE(ABORT, 'synthetic audit write failure'); END""")
        db.commit()
    rows_before, schema_before = _rows(path), _schema(path)
    source_before = library["source"].read_bytes()
    actions = {
        "rename": lambda: editor.rename_game(alpha, "Must Roll Back", confirmed=True),
        "alias": lambda: editor.add_source_alias(alpha, "Must Roll Back", platform="PS3", confirmed=True),
        "keep_separate": lambda: editor.keep_separate(alpha, beta, confirmed=True),
        "review_later": lambda: editor.review_later(
            (alpha, beta), "similar_title_review", "b" * 64, confirmed=True),
    }
    with pytest.raises(sqlite3.IntegrityError, match="synthetic audit write failure"):
        actions[operation]()
    assert _rows(path) == rows_before
    assert _schema(path) == schema_before
    assert library["source"].read_bytes() == source_before
    assert _rows(editor.backup_path) == rows_before
    with closing(sqlite3.connect(editor.backup_path)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_backup_is_taken_with_writer_reserved_and_before_first_write(library, monkeypatch):
    path, editor = library["path"], library["editor"]
    before = _rows(path)
    original_backup = editor._make_backup
    observed = []

    def backup_with_contending_writer():
        with closing(sqlite3.connect(path, timeout=0)) as contender:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                contender.execute("INSERT INTO games(id,title) VALUES ('contender','Must Not Commit')")
        assert _rows(path) == before
        backup = original_backup()
        assert _rows(Path(backup)) == before
        observed.append(backup)
        return backup

    monkeypatch.setattr(editor, "_make_backup", backup_with_contending_writer)
    assert editor.rename_game(library["alpha"], "Alpha Curated", confirmed=True).changed
    assert len(observed) == 1
    assert all(row[0] != "contender" for row in _rows(path)["games"])


def test_stale_preview_does_not_rotate_backup_or_discard_concurrent_work(library, monkeypatch):
    path, editor = library["path"], library["editor"]
    alpha = library["alpha"]
    editor.add_source_alias(alpha, "Seed Alias", platform="PS3", confirmed=True)
    previous_backup = editor.backup_path.read_bytes()
    preview = editor.preview_rename(alpha, "Alpha Curated")
    concurrent_id = library["core"].create_game("Concurrent Legitimate Game", "DS")
    rows_after_other_writer = _rows(path)

    def unexpected_backup():
        pytest.fail("A stale preview must be rejected before replacing the valid backup")

    monkeypatch.setattr(editor, "_make_backup", unexpected_backup)
    with pytest.raises(ValueError, match="changed|stale|preview"):
        editor.rename_game(alpha, "Alpha Curated", confirmed=True,
                           expected_state=preview.state_token)
    assert _rows(path) == rows_after_other_writer
    assert any(row[0] == concurrent_id for row in _rows(path)["games"])
    assert editor.backup_path.read_bytes() == previous_backup


def test_default_editor_reads_without_initializing_or_allowing_writes(library, tmp_path):
    path = library["path"]
    editor = LibraryTitleEditor(path, tmp_path / "must-not-create-backups")
    rows_before, schema_before = _rows(path), _schema(path)
    alpha, beta = library["alpha"], library["beta"]
    assert editor.preview_rename(alpha, "Alpha Curated").change_needed
    assert editor.aliases(alpha) == ()
    assert editor.separate_pairs() == ()
    assert editor.deferred() == ()
    actions = (
        lambda: editor.rename_game(alpha, "Alpha Curated", confirmed=True),
        lambda: editor.add_source_alias(alpha, "Alternate", platform="PS3", confirmed=True),
        lambda: editor.keep_separate(alpha, beta, confirmed=True),
        lambda: editor.review_later((alpha, beta), "similar_title_review", "c" * 64, confirmed=True),
    )
    for action in actions:
        with pytest.raises(PermissionError):
            action()
    assert _rows(path) == rows_before
    assert _schema(path) == schema_before
    assert not editor.backup_directory.exists()
