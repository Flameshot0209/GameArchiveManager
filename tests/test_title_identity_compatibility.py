"""Compatibility for conservative import identity checks; disposable data only."""
from __future__ import annotations

from contextlib import closing
import csv
from hashlib import sha256
from pathlib import Path
import sqlite3

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.import_execution import ImportExecutionDraft
from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.import_workflow_view import ExecutableImportReviewPanel
from game_archive_manager.library.package_import_coordinator import execute_package_aware_import
from game_archive_manager.library.package_intelligence import HEADINGS
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.pre_import_backup import PreImportBackup
from game_archive_manager.library.transactional_import import ImportDecision, execute_approved_import


def source_row(title, platform="PS3", *, package="", covered="", count="1", status="No"):
    return (title, platform, package, covered, count, "Yes", status)


def write_source(folder, rows, name="source.csv"):
    path = folder / name
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(HEADINGS)
        writer.writerows(rows)
    return path


def state(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        return tuple(db.iterdump())


@pytest.fixture
def environment(tmp_path):
    path = tmp_path / "library.sqlite3"
    core = LibraryDatabase(path)
    core.initialize()
    physical = PhysicalCollection(path)
    physical.initialize()
    digital = DigitalArchive(path)
    digital.initialize()
    return path, core, physical, digital, tmp_path / "backups"


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


def package_import(plan, choices, path, backups):
    return execute_package_aware_import(
        plan, choices, database_path=path, backup_directory=backups,
        confirmed=True, approve_packages=True,
    )


def test_valid_qualified_console_group_and_package_reimport_are_unchanged(environment, tmp_path):
    path, core, _, digital, backups = environment
    source = write_source(tmp_path, [
        source_row("Collection", "PS4", covered="Alpha | Beta", count="2"),
        source_row("Sonic Colors (DS version)", "DS", status="Yes"),
        source_row("Sonic Colors (Wii version)", "Wii"),
    ])
    source_before = source.read_bytes()
    plan = prepare_import(source)
    choices = (ImportDecision(2, "skip"), ImportDecision(3, "create_game"),
               ImportDecision(4, "create_game"))

    first = package_import(plan, choices, path, backups)
    games = core.list_games()
    assert {game["title"] for game in games} == {"Alpha", "Beta", "Sonic Colors"}
    sonic = next(game for game in games if game["title"] == "Sonic Colors")
    versions = core.list_versions(sonic["id"])
    assert {version["platform"] for version in versions} == {"DS", "Wii"}
    assert sum(version["is_preferred"] for version in versions) == 1
    assert first.created_packages == 1 and first.linked_members == 2
    ds = next(version for version in versions if version["platform"] == "DS")
    record = digital.get_record(ds["id"])
    assert record["origin"] == "imported" and record["sha256"] is None
    assert len(digital.history(ds["id"])) == 1
    with closing(sqlite3.connect(path)) as db:
        provenance = db.execute("""SELECT title_snapshot,platform_snapshot,game_id,version_id
            FROM spreadsheet_import_rows WHERE source_row IN (3,4) ORDER BY source_row""").fetchall()
        assert [row[:2] for row in provenance] == [
            ("Sonic Colors (DS version)", "DS"), ("Sonic Colors (Wii version)", "Wii")]
        assert {row[2] for row in provenance} == {sonic["id"]}
        assert {row[3] for row in provenance} == {version["id"] for version in versions}
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    saved_state = state(path)
    backup = Path(first.games.backup_path)
    backup_before = backup.read_bytes()

    repeated = package_import(plan, choices, path, backups)
    assert repeated.games.backup_path is None
    assert repeated.previously_imported_packages == 1
    assert repeated.games.already_imported == 2
    assert state(path) == saved_state
    assert backup.read_bytes() == backup_before
    assert source.read_bytes() == source_before


def test_manual_alias_and_add_version_preserve_owned_verified_package_member(environment, tmp_path):
    path, core, physical, digital, backups = environment
    game_id = core.create_game("Canonical Game", "PS3")
    version_id = core.list_versions(game_id)[0]["id"]
    physical.set_copies(version_id, "Owner", 2)
    payload = tmp_path / "synthetic-content.bin"
    payload.write_bytes(b"synthetic verification fixture")
    verified = digital.verify_file(version_id, payload, sha256(payload.read_bytes()).hexdigest())
    history_before = digital.history(version_id)
    source = write_source(tmp_path, [
        source_row("Store Label (PS3)", "PS3", package="Reviewed Pair", status="Yes"),
        source_row("Independent Game", "PS3", package="Reviewed Pair"),
        source_row("Store Label (PS4 version)", "PS4", status="Yes"),
    ])
    source_before = source.read_bytes()
    plan = prepare_import(source)
    draft = ImportExecutionDraft(plan, database_path=path, backup_directory=backups)
    draft.match_version(2, version_id, confirm_title_mismatch=True)
    draft.create_new(3)
    draft.attach_version(4, game_id, confirm_title_mismatch=True)

    result = package_import(plan, draft.decisions(), path, backups)
    assert result.games.matched_versions == 1 and result.games.added_versions == 1
    assert result.package_created_games == 0
    assert physical.total_copies(version_id) == 2
    assert digital.get_record(version_id) == verified
    assert digital.history(version_id) == history_before
    assert payload.read_bytes() == b"synthetic verification fixture"
    versions = core.list_versions(game_id)
    assert {version["platform"] for version in versions} == {"PS3", "PS4"}
    assert next(version for version in versions if version["is_preferred"])["id"] == version_id
    assert {game["title"] for game in core.list_games()} == {"Canonical Game", "Independent Game"}
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM archive_package_members WHERE version_id=?",
                          (version_id,)).fetchone()[0] == 1
        assert db.execute("SELECT title_snapshot FROM spreadsheet_import_rows WHERE source_row=2").fetchone()[0] == "Store Label (PS3)"
        assert db.execute("SELECT game_id FROM spreadsheet_import_rows WHERE source_row=4").fetchone()[0] == game_id
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    saved_state = state(path)
    backup_before = Path(result.games.backup_path).read_bytes()
    repeated = package_import(plan, draft.decisions(), path, backups)
    assert repeated.games.backup_path is None
    assert state(path) == saved_state
    assert Path(result.games.backup_path).read_bytes() == backup_before
    assert source.read_bytes() == source_before


def test_explicit_qualified_duplicate_override_and_repeat_preserve_separate_identity(environment, tmp_path):
    path, core, _, _, backups = environment
    original = core.create_game("Example Adventure (PS2)", "PS2")
    source = write_source(tmp_path, [source_row("Example Adventure (PS2 version)", "PS2")])
    plan = prepare_import(source)
    choice = (ImportDecision(2, "create_game", allow_duplicate=True),)
    first = execute_approved_import(plan, choice, database_path=path, backup_directory=backups)
    games = core.list_games()
    assert len(games) == 2 and original in {game["id"] for game in games}
    assert {game["title"] for game in games} == {"Example Adventure (PS2)", "Example Adventure (PS2 version)"}
    saved_state = state(path)
    backup_before = Path(first.backup_path).read_bytes()
    second = execute_approved_import(plan, choice, database_path=path, backup_directory=backups)
    assert second.already_imported == 1 and second.backup_path is None
    assert state(path) == saved_state
    assert Path(first.backup_path).read_bytes() == backup_before


def test_public_explicit_separate_decision_accepts_qualified_equivalent(environment, tmp_path):
    path, core, _, _, backups = environment
    core.create_game("Example Adventure (PS2)", "PS2")
    source = write_source(tmp_path, [source_row("Example Adventure (PS2 version)", "PS2")])
    draft = ImportExecutionDraft(prepare_import(source), database_path=path, backup_directory=backups)
    with pytest.raises(PermissionError, match="explicit confirmation"):
        draft.create_separate(2)
    draft.create_separate(2, confirm_separate=True)
    assert draft.decision_for(2).allow_duplicate is True
    result = draft.execute(confirmed=True)
    assert result.created_games == 1 and len(core.list_games()) == 2


@pytest.mark.parametrize("left,right", [
    ("Final Fantasy VII", "Final Fantasy VIII"),
    ("Silent Hill 2", "Silent Hill 2 Remake"),
    ("Persona 5", "Persona 5 Royal"),
    ("Adventure", "Adventure GOTY"),
    ("Adventure (USA)", "Adventure (Europe)"),
    ("Adventure (Wii version)", "Adventure (PS2 version)"),
    ("Unrelated Space Game", "Different Puzzle Game"),
], ids=["sequel", "remake", "edition", "goty", "region", "wrong-console-tag", "unrelated"])
def test_distinct_titles_remain_separate_importable_games(environment, tmp_path, left, right):
    path, core, _, _, backups = environment
    source = write_source(tmp_path, [source_row(left, "PS2"), source_row(right, "PS2")])
    original_source = source.read_bytes()
    result = execute_approved_import(
        prepare_import(source), (ImportDecision(2, "create_game"), ImportDecision(3, "create_game")),
        database_path=path, backup_directory=backups,
    )
    assert result.created_games == 2
    assert {game["title"] for game in core.list_games()} == {left, right}
    assert source.read_bytes() == original_source


def test_ordinary_different_console_creation_does_not_force_merge(environment, tmp_path):
    path, core, _, _, backups = environment
    original = core.create_game("Example Adventure (PS2 version)", "PS2")
    source = write_source(tmp_path, [source_row("Example Adventure (PS3 version)", "PS3")])
    result = execute_approved_import(
        prepare_import(source), (ImportDecision(2, "create_game"),),
        database_path=path, backup_directory=backups,
    )
    games = core.list_games()
    assert result.created_games == 1 and len(games) == 2
    assert original in {game["id"] for game in games}
    assert sum(len(core.list_versions(game["id"])) for game in games) == 2


@pytest.mark.parametrize("reverse", [False, True], ids=["attach-first", "create-first"])
def test_pending_console_evidence_protects_existing_version_identity(environment, tmp_path, reverse):
    path, core, _, _, backups = environment
    game_id = core.create_game("Example Adventure (PS3 version)", "PS2")
    rows = [source_row("Reviewed Store Label", "PS3"),
            source_row("Example Adventure (PS2 version)", "PS2")]
    if reverse:
        rows.reverse()
    source = write_source(tmp_path, rows)
    plan = prepare_import(source)
    choices = tuple(ImportDecision(n, "add_version", game_id=game_id)
                    if item[1] == "PS3" else ImportDecision(n, "create_game")
                    for n, item in enumerate(rows, 2))
    before_db, before_source = path.read_bytes(), source.read_bytes()
    # Attaching the actual PS3 version makes the stored PS3 suffix a trusted
    # redundant name for this game's existing PS2 version as well.
    with pytest.raises(ValueError, match="existing title/platform"):
        execute_approved_import(plan, choices, database_path=path, backup_directory=backups)
    assert path.read_bytes() == before_db
    assert source.read_bytes() == before_source
    assert not backups.exists()


def test_stale_group_collision_rolls_back_new_records_and_retains_existing_package(environment, tmp_path):
    path, core, physical, digital, backups = environment
    seed_source = write_source(tmp_path, [
        source_row("Existing Alpha", package="Existing Pair", status="Yes"),
        source_row("Existing Beta", package="Existing Pair"),
    ], name="existing.csv")
    seed = package_import(
        prepare_import(seed_source), (ImportDecision(2, "create_game"), ImportDecision(3, "create_game")),
        path, backups,
    )
    owned = next(game for game in core.list_games() if game["title"] == "Existing Alpha")
    owned_version = core.list_versions(owned["id"])[0]["id"]
    physical.set_copies(owned_version, "Owner", 1)
    history_before = digital.history(owned_version)
    source = write_source(tmp_path, [
        source_row("New Collection", "PS4", covered="New Alpha | New Beta", count="2"),
        source_row("Sonic Colors (DS version)", "DS"),
        source_row("Sonic Colors (Wii version)", "Wii"),
    ])
    plan = prepare_import(source)
    core.create_game("Sonic Colors (PS2 version)", "PS2")
    before_state, before_bytes = state(path), path.read_bytes()
    sources_before = (seed_source.read_bytes(), source.read_bytes())
    backup = Path(seed.games.backup_path)
    backup_before = backup.read_bytes()

    with pytest.raises(ValueError, match=r"(?i)(identity|collision|already has|shared title|logical game)"):
        package_import(plan, (ImportDecision(2, "skip"), ImportDecision(3, "create_game"),
                              ImportDecision(4, "create_game")), path, backups)
    assert path.read_bytes() == before_bytes and state(path) == before_state
    assert physical.total_copies(owned_version) == 1
    assert digital.history(owned_version) == history_before
    assert (seed_source.read_bytes(), source.read_bytes()) == sources_before
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM archive_packages").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM archive_package_members").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM spreadsheet_import_rows").fetchone()[0] == 2
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    PreImportBackup(path, backups).inspect_backup()
    # Early rejection retains the prior snapshot; rejection after staging must
    # instead leave a validated snapshot of the complete pre-import database.
    assert backup.read_bytes() == backup_before or state(backup) == before_state


def test_safe_new_and_console_group_auto_approval_remain_available(environment, tmp_path, qapp, monkeypatch):
    path, _, _, _, backups = environment
    source = write_source(tmp_path, [
        source_row("A Clearly Unrelated New Game", "PS3"),
        source_row("Sonic Colors (DS version)", "DS"),
        source_row("Sonic Colors (Wii version)", "Wii"),
    ])
    before = path.read_bytes()
    panel = ExecutableImportReviewPanel(path, backups)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
    try:
        panel.load_file(source)
        report = panel.auto_review_ui.scan()
        assert report is not None and 2 in report.safe_new_rows
        assert panel.draft.decision_for(3).action == "create_game"
        assert panel.draft.decision_for(4).action == "create_game"
        assert panel.auto_review_ui.approve_all_safe() == 1
        assert panel.draft.summary().unresolved == 0
        assert panel.execute_button.isEnabled()
        assert path.read_bytes() == before and not backups.exists()
    finally:
        panel.close()


def test_ambiguous_group_does_not_block_unrelated_safe_new_approval(environment, tmp_path, qapp, monkeypatch):
    path, core, _, _, backups = environment
    core.create_game("Sonic Colors (PS2 version)", "PS2")
    source = write_source(tmp_path, [
        source_row("Sonic Colors (DS version)", "DS"),
        source_row("Sonic Colors (Wii version)", "Wii"),
        source_row("Unrelated Puzzle Adventure", "PS3"),
    ])
    before = path.read_bytes()
    panel = ExecutableImportReviewPanel(path, backups)
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
    try:
        panel.load_file(source)
        assert panel.auto_review_ui.scan() is not None
        assert panel.auto_review_ui.approve_all_safe() == 1
        assert panel.draft.decision_for(2) is None and panel.draft.decision_for(3) is None
        assert panel.draft.decision_for(4).action == "create_game"
        assert panel.draft.summary().unresolved == 2
        assert not panel.execute_button.isEnabled()
        assert path.read_bytes() == before and not backups.exists()
    finally:
        panel.close()


@pytest.mark.parametrize("create_first", [False, True], ids=["attach-first", "create-first"])
@pytest.mark.parametrize("allow_duplicate", [False, True], ids=["ordinary-create", "explicit-separate"])
def test_pending_attachment_reserves_target_identity_in_either_order(
    environment, tmp_path, create_first, allow_duplicate,
):
    path, core, _, _, backups = environment
    game_id = core.create_game("Example Adventure", "PS2")
    rows = [source_row("Example Adventure (PS3)", "PS3"),
            source_row("Example Adventure (PS3 version)", "PS3")]
    if create_first:
        rows.reverse()
    source = write_source(tmp_path, rows)
    plan = prepare_import(source)
    attach_row, create_row = (3, 2) if create_first else (2, 3)
    choices = tuple(sorted((
        ImportDecision(attach_row, "add_version", game_id=game_id),
        ImportDecision(create_row, "create_game", allow_duplicate=allow_duplicate),
    ), key=lambda decision: decision.source_row))
    before, source_before = path.read_bytes(), source.read_bytes()

    if not allow_duplicate:
        with pytest.raises(ValueError, match=r"(?i)(duplicate|identity|existing title/platform|collision)"):
            execute_approved_import(plan, choices, database_path=path, backup_directory=backups)
        assert path.read_bytes() == before
        assert not backups.exists()
    else:
        result = execute_approved_import(plan, choices, database_path=path, backup_directory=backups)
        assert result.added_versions == 1 and result.created_games == 1
        assert len(core.list_games()) == 2
        assert {version["platform"] for version in core.list_versions(game_id)} == {"PS2", "PS3"}
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        saved_state = state(path)
        backup_before = Path(result.backup_path).read_bytes()
        repeated = execute_approved_import(plan, choices, database_path=path, backup_directory=backups)
        assert repeated.backup_path is None and repeated.already_imported == 2
        assert state(path) == saved_state
        assert Path(result.backup_path).read_bytes() == backup_before
    assert source.read_bytes() == source_before


@pytest.mark.parametrize("create_first", [False, True], ids=["attach-first", "create-first"])
def test_pending_manual_alias_reserves_actual_target_not_source_label(environment, tmp_path, create_first):
    path, core, _, _, backups = environment
    game_id = core.create_game("Actual Game", "PS2")
    source = write_source(tmp_path, [source_row("Source Alias", "PS3"),
                                     source_row("Source Alias", "PS3")])
    plan = prepare_import(source)
    attach_row, create_row = (3, 2) if create_first else (2, 3)
    choices = tuple(sorted((
        ImportDecision(attach_row, "add_version", game_id=game_id),
        ImportDecision(create_row, "create_game"),
    ), key=lambda decision: decision.source_row))
    source_before = source.read_bytes()
    result = execute_approved_import(plan, choices, database_path=path, backup_directory=backups)
    assert result.added_versions == 1 and result.created_games == 1
    games = core.list_games()
    assert {game["title"] for game in games} == {"Actual Game", "Source Alias"}
    alias_id = next(game["id"] for game in games if game["title"] == "Source Alias")
    assert alias_id != game_id
    assert {version["platform"] for version in core.list_versions(game_id)} == {"PS2", "PS3"}
    assert [version["platform"] for version in core.list_versions(alias_id)] == ["PS3"]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT game_id FROM spreadsheet_import_rows WHERE source_row=?",
                          (attach_row,)).fetchone()[0] == game_id
        assert db.execute("SELECT game_id FROM spreadsheet_import_rows WHERE source_row=?",
                          (create_row,)).fetchone()[0] == alias_id
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    before = state(path)
    backup_before = Path(result.backup_path).read_bytes()
    repeated = execute_approved_import(plan, choices, database_path=path, backup_directory=backups)
    assert repeated.backup_path is None and repeated.already_imported == 2
    assert state(path) == before and Path(result.backup_path).read_bytes() == backup_before
    assert source.read_bytes() == source_before


def test_existing_qualified_title_identity_applies_to_every_stored_console(environment, tmp_path):
    path, core, _, _, backups = environment
    game_id = core.create_game("Example Adventure (PS2 version)", "PS2")
    core.add_version(game_id, "PS3")
    source = write_source(tmp_path, [source_row("Example Adventure (PS3 version)", "PS3")])
    plan = prepare_import(source)
    before, source_before = path.read_bytes(), source.read_bytes()
    with pytest.raises(ValueError, match=r"(?i)(duplicate|identity|existing title/platform|collision)"):
        execute_approved_import(plan, (ImportDecision(2, "create_game"),),
                                database_path=path, backup_directory=backups)
    assert path.read_bytes() == before and source.read_bytes() == source_before
    assert not backups.exists()


def test_existing_wrong_console_suffix_is_not_trusted_without_that_version(environment, tmp_path):
    path, core, _, _, backups = environment
    original = core.create_game("Example Adventure (Wii version)", "PS2")
    source = write_source(tmp_path, [source_row("Example Adventure (PS2 version)", "PS2")])
    result = execute_approved_import(
        prepare_import(source), (ImportDecision(2, "create_game"),),
        database_path=path, backup_directory=backups,
    )
    games = core.list_games()
    assert result.created_games == 1 and len(games) == 2
    assert original in {game["id"] for game in games}
    assert {game["title"] for game in games} == {
        "Example Adventure (Wii version)", "Example Adventure (PS2 version)"}
