"""Synthetic staged-row review never authorizes or executes an import."""
from __future__ import annotations

from dataclasses import replace
from hashlib import sha256

import pytest
from PySide6.QtWidgets import QApplication

from game_archive_manager.library.import_workflow_demo import prepare_demo_environment
from game_archive_manager.library.import_workflow_view import ExecutableImportReviewPanel
from game_archive_manager.library.staged_identity_review import staged_identity_evidence


@pytest.fixture(autouse=True)
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


def preview(plan, row, games, aliases=(), limit=8):
    return staged_identity_evidence(
        plan, row, existing_games=games, existing_aliases=aliases,
        max_candidates=limit,
    )


def test_staged_row_retains_exact_source_provenance_and_original_plan(tmp_path):
    path, source = prepare_demo_environment(tmp_path)
    panel = ExecutableImportReviewPanel(path, tmp_path / "backups")
    try:
        panel.load_file(source)
        plan = panel.session.plan
        row = plan.rows[0]
        original = plan.as_dict()
        evidence = preview(plan, row, panel.draft.existing_games,
                           panel.draft.existing_aliases)
        assert evidence.source_row == row.source_row
        assert evidence.worksheet == plan.worksheet
        assert evidence.source_sha256 == plan.source_sha256
        assert evidence.source_title == row.title_or_package
        assert evidence.source_platform == row.platform
        assert plan.as_dict() == original
        assert all(c.game_id in {g["id"] for g in panel.draft.existing_games}
                   for c in evidence.candidates)
        assert panel.draft.summary().unresolved == len(plan.rows)
    finally:
        panel.close()


def test_two_saved_game_ids_remain_distinct_candidates(tmp_path):
    path, source = prepare_demo_environment(tmp_path)
    panel = ExecutableImportReviewPanel(path, tmp_path / "backups")
    try:
        panel.load_file(source)
        plan = panel.session.plan
        row = plan.rows[0]
        same_title = row.title_or_package
        game = {"id": "stored-a", "title": same_title,
                "versions": ({"id": "v-a", "platform": row.platform, "edition": ""},)}
        other = {"id": "stored-b", "title": same_title,
                 "versions": ({"id": "v-b", "platform": row.platform, "edition": "Complete"},)}
        evidence = preview(plan, row, (other, game))
        assert [c.game_id for c in evidence.candidates] == ["stored-a", "stored-b"]
        assert "version ID: v-a" in evidence.as_text()
        assert "version ID: v-b" in evidence.as_text()
        assert "NOT approved matches" in evidence.as_text()
        assert all(c.game_id != str(row.source_row) for c in evidence.candidates)
        limited = preview(plan, row, (other, game), limit=1)
        assert limited.truncated and len(limited.candidates) == 1
    finally:
        panel.close()


def test_scoped_alias_is_candidate_only_on_its_console(tmp_path):
    path, source = prepare_demo_environment(tmp_path)
    panel = ExecutableImportReviewPanel(path, tmp_path / "backups")
    try:
        panel.load_file(source)
        plan = panel.session.plan
        row = plan.rows[0]
        game = {"id": "stored", "title": "Different Game",
                "versions": ({"id": "v", "platform": row.platform, "edition": ""},)}
        alias = {"game_id": "stored", "source_title": row.title_or_package,
                 "platform": row.platform}
        correct = preview(plan, row, (game,), (alias,))
        assert len(correct.candidates) == 1
        assert "alias" in correct.candidates[0].basis
        wrong = {**alias, "platform": "Definitely Different Console"}
        assert not preview(plan, row, (game,), (wrong,)).candidates
        assert not preview(plan, row, (game,), ()).candidates
    finally:
        panel.close()


def test_sequel_does_not_become_a_title_match(tmp_path):
    path, source = prepare_demo_environment(tmp_path)
    panel = ExecutableImportReviewPanel(path, tmp_path / "backups")
    try:
        panel.load_file(source)
        plan = panel.session.plan
        row = plan.rows[0]
        sequel = {"id": "sequel", "title": row.title_or_package + " 2",
                  "versions": ({"id": "sequel-version", "platform": row.platform,
                                "edition": ""},)}
        evidence = preview(plan, row, (sequel,))
        assert not evidence.candidates
        assert not evidence.truncated
        with pytest.raises(ValueError):
            preview(plan, row, (), limit=0)
        with pytest.raises(ValueError):
            preview(plan, replace(row, source_row=99999), ())
    finally:
        panel.close()


def test_selected_row_displays_review_without_writes(tmp_path):
    app = QApplication.instance() or QApplication([])
    path, source = prepare_demo_environment(tmp_path)
    before_source = sha256(source.read_bytes()).hexdigest()
    before_db = sha256(path.read_bytes()).hexdigest()
    panel = ExecutableImportReviewPanel(path, tmp_path / "backups")
    try:
        panel.load_file(source)
        index = panel.filter.mapFromSource(panel.model.index(0, 0))
        assert index.isValid()
        panel.table.setCurrentIndex(index)
        panel.table.selectRow(index.row())
        app.processEvents()
        detail = panel.details.toPlainText()
        assert "STAGED SOURCE ROW" in detail
        assert panel.session.plan.source_sha256 in detail
        assert "Candidate game ID:" in detail
        assert "Review only." in detail
        assert panel.draft.summary().unresolved == len(panel.session.plan.rows)
    finally:
        panel.close()
    assert sha256(source.read_bytes()).hexdigest() == before_source
    assert sha256(path.read_bytes()).hexdigest() == before_db
    assert not (tmp_path / "backups").exists()
