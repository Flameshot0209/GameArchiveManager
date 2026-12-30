"""Bounded staged-game evidence prioritizes display relevance, never imports."""
from __future__ import annotations

from hashlib import sha256

from PySide6.QtWidgets import QApplication

from game_archive_manager.library.import_workflow_demo import prepare_demo_environment
from game_archive_manager.library.import_workflow_view import ExecutableImportReviewPanel
from game_archive_manager.library.staged_identity_review import staged_identity_evidence


def _game(game_id, title, platform, *, edition=""):
    return {
        "id": game_id,
        "title": title,
        "versions": (
            {"id": f"version-{game_id}", "platform": platform,
             "edition": edition},
        ),
    }


def _loaded_review(tmp_path):
    app = QApplication.instance() or QApplication([])
    database, source = prepare_demo_environment(tmp_path)
    panel = ExecutableImportReviewPanel(database, tmp_path / "backups")
    panel.load_file(source)
    return panel, database, source


def test_same_console_title_survives_cap_before_other_console_labels(tmp_path):
    panel, database, source = _loaded_review(tmp_path)
    try:
        plan = panel.session.plan
        row = plan.rows[0]
        originals = plan.as_dict()
        baseline_db = sha256(database.read_bytes()).hexdigest()
        baseline_source = sha256(source.read_bytes()).hexdigest()

        games = tuple(
            _game(f"another-{i:02d}", "Example Adventure", "GameCube")
            for i in range(10)
        ) + (_game("z-direct", "Example Adventure", "PS2"),)
        evidence = staged_identity_evidence(
            plan, row, existing_games=games, max_candidates=1,
        )
        assert [candidate.game_id for candidate in evidence.candidates] == [
            "z-direct"
        ]
        assert evidence.candidates[0].basis == "same-console saved-title label"
        assert evidence.truncated
        assert "AMBIGUOUS" in evidence.as_text()
        assert "INCOMPLETE" in evidence.as_text()
        assert "NOT a recommendation" in evidence.as_text()
        assert plan.as_dict() == originals
        assert panel.draft.summary().unresolved == len(plan.rows)
        assert sha256(database.read_bytes()).hexdigest() == baseline_db
        assert sha256(source.read_bytes()).hexdigest() == baseline_source
        assert not (tmp_path / "backups").exists()
    finally:
        panel.close()


def test_title_alias_console_evidence_order_and_distinct_ids(tmp_path):
    panel, database, source = _loaded_review(tmp_path)
    try:
        plan = panel.session.plan
        row = plan.rows[0]
        games = (
            _game("alias-other", "AAA unrelated", "GameCube"),
            _game("label-other", "Example Adventure", "GameCube"),
            _game("alias-same", "BBB unrelated", "PS2"),
            _game("label-same-b", "Example Adventure", "PS2", edition="Special"),
            _game("label-same-a", "Example Adventure", "PS2"),
        )
        aliases = (
            {"game_id": "alias-other", "source_title": row.title_or_package,
             "platform": ""},
            {"game_id": "alias-same", "source_title": row.title_or_package,
             "platform": "PS2"},
        )
        evidence = staged_identity_evidence(
            plan, row, existing_games=games, existing_aliases=aliases,
        )
        assert [candidate.game_id for candidate in evidence.candidates] == [
            "label-same-a", "label-same-b", "alias-same",
            "label-other", "alias-other",
        ]
        assert len({candidate.game_id for candidate in evidence.candidates}) == 5
        assert evidence.candidates[1].versions[0][2] == "Special"
        assert all(candidate.game_id != str(row.source_row)
                   for candidate in evidence.candidates)
        assert "AMBIGUOUS" in evidence.as_text()
        assert not evidence.truncated
        assert panel.draft.summary().unresolved == len(plan.rows)
    finally:
        panel.close()


def test_single_saved_candidate_is_not_labelled_ambiguous(tmp_path):
    panel, database, source = _loaded_review(tmp_path)
    try:
        plan = panel.session.plan
        row = plan.rows[0]
        evidence = staged_identity_evidence(
            plan, row,
            existing_games=(
                _game("one", "Example Adventure", "PS2"),
                _game("unrelated", "Different sequel 2", "PS2"),
            ),
        )
        assert [candidate.game_id for candidate in evidence.candidates] == ["one"]
        assert "AMBIGUOUS" not in evidence.as_text()
        assert "NOT approved matches" in evidence.as_text()
        assert not evidence.truncated
    finally:
        panel.close()
