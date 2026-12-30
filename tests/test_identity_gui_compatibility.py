"""Qt approval boundaries for advisory candidates and explicit identity choices.

Classifier-result injection isolates warnings discovered after initial mapping;
all source files, databases and backups remain disposable pytest fixtures.
"""

from dataclasses import replace
import csv

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from game_archive_manager.library import import_auto_review_gui
from game_archive_manager.library.auto_review import NEW_GAME, SIMILAR_TITLE
from game_archive_manager.library.cross_console_identity import plan_console_identities
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.import_workflow_view import ExecutableImportReviewPanel
from game_archive_manager.library.package_intelligence import HEADINGS
from game_archive_manager.library.physical import PhysicalCollection


@pytest.fixture(scope="module")
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def review(tmp_path, qapp, monkeypatch):
    database = tmp_path / "library.sqlite3"
    core = LibraryDatabase(database)
    core.initialize()
    PhysicalCollection(database).initialize()
    DigitalArchive(database).initialize()
    game_id = core.create_game("Previously Curated Game", "PS2")
    version_id = core.list_versions(game_id)[0]["id"]
    panel = ExecutableImportReviewPanel(database, tmp_path / "backups")
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Yes)
    yield panel, database, game_id, version_id, tmp_path
    panel.close()


def source_file(folder, rows):
    source = folder / "games.csv"
    with source.open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(HEADINGS)
        writer.writerows((title, platform, "", "", "1", "Yes", "No")
                         for title, platform in rows)
    return source


@pytest.mark.parametrize("warning", ["existing-candidate", "truncated-search"])
@pytest.mark.parametrize("sibling_category", [NEW_GAME, SIMILAR_TITLE])
def test_advisory_warning_holds_siblings_through_all_auto_approval_paths(
    review, monkeypatch, warning, sibling_category,
):
    panel, database, game_id, _, folder = review
    source = source_file(folder, [
        ("Sonic Colors (DS version)", "DS"),
        ("Sonic Colors (Wii version)", "Wii"),
        ("Unrelated Puzzle", "GBA"),
    ])
    panel.load_file(source)
    original_classify = import_auto_review_gui.classify_import

    def advisory_report(*args, **kwargs):
        report = original_classify(*args, **kwargs)
        first, sibling, unrelated = report.rows
        first = replace(first, category=SIMILAR_TITLE, recommendation="manual_review",
                        candidate_game_ids=(game_id,) if warning == "existing-candidate" else ())
        sibling = replace(sibling, category=sibling_category,
                          recommendation="create_game" if sibling_category == NEW_GAME else "manual_review")
        return replace(report, rows=(first, sibling, unrelated),
                       truncated_similarity_rows=(2,) if warning == "truncated-search" else ())

    monkeypatch.setattr(import_auto_review_gui, "classify_import", advisory_report)
    before_db, before_source = database.read_bytes(), source.read_bytes()
    panel.auto_review_ui.scan()
    assert panel.draft.decision_for(2) is None
    assert panel.draft.decision_for(3) is None
    assert not panel.auto_review_ui.cross_console_groups
    # The same warning must survive both automatic source-similarity approval
    # and later Safe New bulk approval, without blocking unrelated safe games.
    assert panel.auto_review_ui.approve_all_safe() == 1
    assert panel.draft.decision_for(2) is None
    assert panel.draft.decision_for(3) is None
    assert panel.draft.decision_for(4).action == "create_game"
    assert panel.draft.summary().unresolved == 2
    assert not panel.execute_button.isEnabled()
    assert database.read_bytes() == before_db
    assert source.read_bytes() == before_source
    assert not (folder / "backups").exists()


@pytest.mark.parametrize("manual_action", ["skip", "use_version", "separate"])
def test_explicit_identity_choices_survive_repeated_auto_review(review, manual_action):
    panel, database, _, version_id, folder = review
    source = source_file(folder, [
        ("Example Adventure (PS2)", "PS2"),
        ("Example Adventure (PS2 version)", "PS2"),
        ("Unrelated Puzzle", "GBA"),
    ])
    panel.load_file(source)
    if manual_action == "skip":
        panel.draft.skip(2)
        panel.session.skip(2)
    elif manual_action == "use_version":
        panel.draft.match_version(2, version_id, confirm_title_mismatch=True)
    else:
        panel.draft.create_separate(2, confirm_separate=True)
    chosen = panel.draft.decision_for(2)
    before_db, before_source = database.read_bytes(), source.read_bytes()
    panel.auto_review_ui.scan()
    assert panel.auto_review_ui.approve_all_safe() == 1
    panel.auto_review_ui.scan()
    assert panel.draft.decision_for(2) == chosen
    assert panel.draft.decision_for(3) is None
    assert panel.draft.decision_for(4).action == "create_game"
    assert panel.draft.summary().unresolved == 1
    assert not panel.execute_button.isEnabled()
    assert database.read_bytes() == before_db
    assert source.read_bytes() == before_source
    assert not (folder / "backups").exists()


def test_console_group_planner_keeps_filtered_source_duplicate_in_identity_check(tmp_path):
    source = source_file(tmp_path, [
        ("Sonic Colors (DS version)", "DS"),
        ("Sonic Colors (DS)", "DS"),
        ("Sonic Colors (Wii)", "Wii"),
    ])
    plan = prepare_import(source)
    assert plan.rows[1].resolution == "requires_review"
    assert plan_console_identities(plan) == ()


def test_duplicate_console_blocks_entire_three_row_identity_in_gui(review):
    panel, database, _, _, folder = review
    source = source_file(folder, [
        ("Sonic Colors (DS version)", "DS"),
        ("Sonic Colors (DS)", "DS"),
        ("Sonic Colors (Wii)", "Wii"),
    ])
    panel.load_file(source)
    before_db, before_source = database.read_bytes(), source.read_bytes()
    panel.auto_review_ui.scan()
    assert not panel.auto_review_ui.cross_console_groups
    assert all(panel.draft.decision_for(number) is None for number in (2, 3, 4))
    assert panel.auto_review_ui.approve_all_safe() == 0
    assert panel.draft.summary().unresolved == 3
    assert not panel.execute_button.isEnabled()
    assert database.read_bytes() == before_db
    assert source.read_bytes() == before_source
    assert not (folder / "backups").exists()
