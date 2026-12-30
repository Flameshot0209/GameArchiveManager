"""Identity safety regressions reproduced against milestone 3574b81.

Every CSV, SQLite database, backup, and Qt widget uses disposable pytest
/tmp data. These tests cover both automatic approval and locked import writes.
"""

from __future__ import annotations

import csv
import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from game_archive_manager.library.cross_console_identity import plan_console_identities
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.import_workflow_view import ExecutableImportReviewPanel
from game_archive_manager.library.package_import_coordinator import execute_package_aware_import
from game_archive_manager.library.package_intelligence import HEADINGS
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.transactional_import import ImportDecision, execute_approved_import


IDENTITY_ERROR = r"(?i)(duplicate|identity|collision|existing title/platform|shared title|logical game)"


def row(title, platform, *, covered="", count="1"):
    return (title, platform, "", covered, count, "Yes", "No")


def write_source(tmp_path, rows):
    source = tmp_path / "synthetic.csv"
    with source.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(HEADINGS)
        writer.writerows(rows)
    return source


@pytest.fixture
def library(tmp_path):
    database = tmp_path / "disposable.sqlite3"
    core = LibraryDatabase(database)
    core.initialize()
    PhysicalCollection(database).initialize()
    DigitalArchive(database).initialize()
    return database, core


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def dialogs(monkeypatch):
    # Only the in-memory safe-approval question is used by these GUI tests.
    # No GUI import button is clicked and no production paths are supplied.
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **kw: QMessageBox.StandardButton.Ok)


def test_existing_qualified_title_blocks_console_group(tmp_path):
    source = write_source(tmp_path, [
        row("Sonic Colors (DS version)", "DS"),
        row("Sonic Colors (Wii version)", "Wii"),
    ])
    before = source.read_bytes()
    plan = prepare_import(source)
    existing = ({
        "id": "existing-game",
        "title": "Sonic Colors (PS2 version)",
        "versions": ({"id": "existing-version", "platform": "PS2", "edition": ""},),
    },)
    groups = plan_console_identities(plan, existing_games=existing)
    assert source.read_bytes() == before
    assert groups == (), "An equivalent existing identity must require review"


def test_gui_preserves_existing_candidate_instead_of_auto_grouping(
    tmp_path, library, qapp, dialogs,
):
    database, core = library
    existing_id = core.create_game("Sonic Colors (PS2 version)", "PS2")
    source = write_source(tmp_path, [
        row("Sonic Colors (DS version)", "DS"),
        row("Sonic Colors (Wii version)", "Wii"),
    ])
    before_db, before_source = database.read_bytes(), source.read_bytes()
    panel = ExecutableImportReviewPanel(database, tmp_path / "backups")
    try:
        panel.load_file(source)
        report = panel.auto_review_ui.scan()
        assert report is not None
        assert any(existing_id in item.candidate_game_ids for item in report.rows)
        assert database.read_bytes() == before_db
        assert source.read_bytes() == before_source
        assert not (tmp_path / "backups").exists()
        decisions = {n: panel.draft.decision_for(n) for n in (2, 3)}
        assert decisions == {2: None, 3: None}, "Existing-library candidates must remain unresolved"
        assert not panel.auto_review_ui.cross_console_groups
        assert panel.draft.summary().unresolved == 2
        assert not panel.execute_button.isEnabled()
    finally:
        panel.close()


def test_locked_package_import_rejects_qualified_existing_identity(tmp_path, library):
    database, core = library
    source = write_source(tmp_path, [
        row("Synthetic Collection", "PS4", covered="Alpha | Beta", count="2"),
        row("Sonic Colors (DS version)", "DS"),
        row("Sonic Colors (Wii version)", "Wii"),
    ])
    plan = prepare_import(source)
    # The conflicting identity appears after planning, simulating stale review.
    core.create_game("Sonic Colors (PS2 version)", "PS2")
    before_db, before_source = database.read_bytes(), source.read_bytes()
    choices = (ImportDecision(2, "skip"), ImportDecision(3, "create_game"),
               ImportDecision(4, "create_game"))
    with pytest.raises(ValueError, match=IDENTITY_ERROR):
        execute_package_aware_import(
            plan, choices, database_path=database,
            backup_directory=tmp_path / "backups",
            confirmed=True, approve_packages=True,
        )
    assert database.read_bytes() == before_db, "Games, versions, provenance and packages must roll back"
    assert source.read_bytes() == before_source


@pytest.mark.parametrize("base_title", [
    "Example Adventure",
    "Example Adventure Legend Heroes",
], ids=["safe-new-bulk-path", "similar-title-scan-path"])
def test_gui_keeps_same_console_suffix_equivalents_out_of_auto_approval(
    tmp_path, library, qapp, dialogs, base_title,
):
    database, _ = library
    source = write_source(tmp_path, [
        row(f"{base_title} (PS2)", "PS2"),
        row(f"{base_title} (PS2 version)", "PS2"),
    ])
    before_db, before_source = database.read_bytes(), source.read_bytes()
    panel = ExecutableImportReviewPanel(database, tmp_path / "backups")
    try:
        panel.load_file(source)
        report = panel.auto_review_ui.scan()
        assert report is not None
        # Exercises both ordinary Safe New bulk approval and automatic
        # source-only similarity approval, depending on the classifier result.
        panel.auto_review_ui.approve_all_safe()
        assert database.read_bytes() == before_db
        assert source.read_bytes() == before_source
        assert not (tmp_path / "backups").exists()
        decisions = {n: panel.draft.decision_for(n) for n in (2, 3)}
        categories = {item.source_row: item.category for item in report.rows}
        assert decisions == {2: None, 3: None}, f"Equivalent same-console titles were approved; {categories=}"
        assert not report.safe_new_rows
        assert not panel.execute_button.isEnabled()
    finally:
        panel.close()


def test_locked_import_rejects_same_console_suffix_equivalent_creates(tmp_path, library):
    database, _ = library
    source = write_source(tmp_path, [
        row("Example Adventure (PS2)", "PS2"),
        row("Example Adventure (PS2 version)", "PS2"),
    ])
    plan = prepare_import(source)
    before_db, before_source = database.read_bytes(), source.read_bytes()
    with pytest.raises(ValueError, match=IDENTITY_ERROR):
        execute_approved_import(
            plan, (ImportDecision(2, "create_game"), ImportDecision(3, "create_game")),
            database_path=database, backup_directory=tmp_path / "backups",
        )
    assert database.read_bytes() == before_db
    assert source.read_bytes() == before_source


def test_locked_import_rechecks_same_console_identity_added_after_planning(tmp_path, library):
    database, core = library
    source = write_source(tmp_path, [row("Example Adventure (PS2 version)", "PS2")])
    plan = prepare_import(source)
    # No duplicate is present in the source or in the original review snapshot.
    # Only validation against the live database can catch this later conflict.
    core.create_game("Example Adventure (PS2)", "PS2")
    before_db, before_source = database.read_bytes(), source.read_bytes()
    with pytest.raises(ValueError, match=IDENTITY_ERROR):
        execute_approved_import(
            plan, (ImportDecision(2, "create_game"),),
            database_path=database, backup_directory=tmp_path / "backups",
        )
    assert database.read_bytes() == before_db
    assert source.read_bytes() == before_source
