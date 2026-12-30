"""No-Qt safety tests for the independent import review decision model."""
import pytest

from game_archive_manager.library.import_mapping import PreparedGameRow, PreparedImport
from game_archive_manager.library.import_review_model import ImportReviewSession
from game_archive_manager.library.transactional_import import ImportDecision


def row(number, intent="pending", resolution="proposed_new", warnings=(), title=None, candidates=()):
    return PreparedGameRow(
        source_row=number, title_or_package=title if title is not None else f"Game {number}",
        platform="PS2", original_status="Yes" if intent == "imported_verified" else "No",
        archival_intent=intent, covered_games="", linked_record="", vimms_search="",
        size_confidence="", covered_count="", archive_package="", resolution=resolution,
        candidate_game_ids=candidates, warnings=warnings, raw_cells=(f"Game {number}", "PS2", "No"),
    )


def plan(*rows):
    return PreparedImport(
        source_file="does-not-exist.csv", source_sha256="0" * 64,
        worksheet="Test", header_row=1, headers=("Game Title", "Console", "Status"),
        column_mapping={"title_or_package": 0, "platform": 1, "status": 2},
        platform_fallback=None, rows=tuple(rows), warnings=(),
    )


def test_no_rows_are_approved_on_load():
    session = ImportReviewSession(plan(row(2), row(3)))
    assert session.summary().unresolved == 2
    assert session.preview_decisions() == ()


def test_new_game_requires_explicit_approval():
    session = ImportReviewSession(plan(row(2)))
    session.approve_new(2)
    assert session.complete_decisions() == (ImportDecision(source_row=2, action="create_game"),)


def test_explicit_skip_can_resolve_flagged_package():
    session = ImportReviewSession(plan(row(3, resolution="requires_review", warnings=("Multi-game package: review each logical game before import",))))
    session.skip(3)
    assert session.complete_decisions()[0].action == "skip"


@pytest.mark.parametrize("rejection", [
    row(4, intent="review_status", resolution="requires_review"),
    row(4, resolution="invalid", title=""),
    row(4, resolution="requires_review", candidates=("game-id",)),
    row(4, resolution="requires_review", warnings=("Duplicate title/platform in source",)),
    row(4, resolution="requires_review", warnings=("Multi-game package: review individual games",)),
])
def test_unsafe_game_cannot_be_approved(rejection):
    session = ImportReviewSession(plan(rejection))
    with pytest.raises(ValueError):
        session.approve_new(4)
    assert session.summary().unresolved == 1


def test_verified_source_status_does_not_invoke_verification():
    session = ImportReviewSession(plan(row(2, intent="imported_verified")))
    session.approve_new(2)
    assert session.preview_decisions()[0].action == "create_game"
    assert session.plan.rows[0].archival_intent == "imported_verified"


def test_reset_removes_previous_approval():
    session = ImportReviewSession(plan(row(2)))
    session.skip(2)
    session.reset(2)
    assert session.summary().unresolved == 1
    with pytest.raises(ValueError):
        session.complete_decisions()


def test_decisions_follow_source_order():
    session = ImportReviewSession(plan(row(5), row(2), row(8)))
    session.skip(8)
    session.approve_new(5)
    session.skip(2)
    assert [d.source_row for d in session.complete_decisions()] == [5, 2, 8]


def test_row_ids_cannot_be_duplicated():
    with pytest.raises(ValueError):
        ImportReviewSession(plan(row(2), row(2)))


def test_unknown_rows_are_rejected():
    session = ImportReviewSession(plan(row(2)))
    with pytest.raises(ValueError):
        session.skip(99)


def test_summary_tracks_every_decision_and_flag():
    session = ImportReviewSession(plan(row(2), row(3, resolution="requires_review"), row(4)))
    session.approve_new(2)
    session.skip(3)
    s = session.summary()
    assert (s.total, s.approved_new, s.skipped, s.unresolved, s.flagged) == (3, 1, 1, 1, 1)
    assert not s.complete


def test_incomplete_review_cannot_build_final_decisions():
    session = ImportReviewSession(plan(row(2), row(3)))
    session.approve_new(2)
    with pytest.raises(ValueError):
        session.complete_decisions()


def test_invalid_plan_type_is_rejected():
    with pytest.raises(TypeError):
        ImportReviewSession([])
