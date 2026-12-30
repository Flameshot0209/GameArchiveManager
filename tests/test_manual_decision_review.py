"""Exact saved search, explicit choice and fixture plan integration only."""
from dataclasses import replace
from uuid import uuid4

import pytest

from game_archive_manager.library import manual_decision_review as module
from game_archive_manager.library.decision_journal import DecisionJournal
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.fixture_acquisition_plan import GeneratedSourceArtifact
from game_archive_manager.library.manual_decision_review import ManualDecisionReview
from test_decision_journal import journal, ambiguous, flag, state, capacity_fixture
from test_persistent_storage_reservations import store
from test_source_adapter import setup, capture, catalog, review
from test_source_selection import candidate
from test_archive_match_catalog import library
from test_fixture_acquisition_plan import zipped, STAGE, DEST


@pytest.fixture
def controller(journal, ambiguous):
    flag(journal, ambiguous)
    return ManualDecisionReview(journal, development_mode=True)


def open_row(controller):
    return controller.open_saved_search(controller.capture().rows[0], confirmed=True)


def test_saved_search_restores_exact_candidates_without_new_search(controller, journal, ambiguous, monkeypatch):
    _, _, _, reviewed = ambiguous
    def forbidden(*args, **kwargs):
        raise AssertionError("Opening saved results must never run a new search")
    monkeypatch.setattr(module, "review_fixture_source", forbidden)
    before = journal.path.read_bytes()
    row, = controller.capture().rows
    assert row.search.result == reviewed.result and row.search.selection == reviewed.selection
    assert row.search.target.version_id == reviewed.selection.request.version_id
    assert row.can_open and not row.selectable_candidate_ids
    assert journal.path.read_bytes() == before
    active = controller.open_saved_search(row, confirmed=True)
    assert active.search == row.search and active.selectable_candidate_ids == ("a", "b")
    assert not active.can_open and active.flag.session_id
    before = journal.path.read_bytes()
    choice = controller.choose_candidate(active, "b")
    assert choice.candidate.candidate_id == "b"
    assert journal.path.read_bytes() == before and state(journal).revision == 2
    later = controller.close_saved_search(active, confirmed=True)
    assert later.flag.status == "deferred" and later.search == row.search
    restored = ManualDecisionReview(DecisionJournal.reopen(journal.path, journal.store_id,
        development_mode=True), development_mode=True)
    reopened = open_row(restored)
    assert reopened.search == row.search and reopened.flag.session_id != active.flag.session_id
    assert reopened.flag.transfer is None


@pytest.mark.parametrize("action", ["open_unconfirmed", "open_foreign", "choose_closed", "close_unconfirmed", "wrong_candidate"])
def test_explicit_actions_and_exact_eligibility(controller, journal, action):
    row = controller.capture().rows[0]
    if action in ("close_unconfirmed", "wrong_candidate"):
        row = open_row(controller)
    before = journal.path.read_bytes()
    with pytest.raises((ValueError, PermissionError)):
        if action == "open_unconfirmed":
            controller.open_saved_search(row)
        elif action == "open_foreign":
            controller.open_saved_search(replace(row, store_id=row.flag.flag_id), confirmed=True)
        elif action == "choose_closed":
            controller.choose_candidate(row, "a")
        elif action == "close_unconfirmed":
            controller.close_saved_search(row)
        else:
            controller.choose_candidate(row, "not-reviewed")
    assert journal.path.read_bytes() == before


def test_stale_review_must_refresh_and_does_not_adopt_new_session(controller, journal, ambiguous, setup):
    row = open_row(controller)
    _, snapshot, _, _ = ambiguous
    other_source = catalog(candidate("x", title="Game Two"), candidate("y", title="Game Two"))
    other_review = review(snapshot, setup[-1], other_source)
    journal.flag(other_review, snapshot, other_source, expected_revision=2, development_mode=True)
    before = journal.path.read_bytes()
    with pytest.raises(ValueError, match="changed"):
        controller.close_saved_search(row, confirmed=True)
    assert journal.path.read_bytes() == before
    fresh = controller.refresh_open_search(row)
    assert fresh.revision == 3 and fresh.flag.session_id == row.flag.session_id
    closed = controller.close_saved_search(fresh, confirmed=True)
    assert closed.flag.status == "deferred"
    new = controller.open_saved_search(closed, confirmed=True)
    with pytest.raises(ValueError, match="superseded"):
        controller.refresh_open_search(row)
    assert new.flag.session_id != row.flag.session_id


@pytest.fixture
def chosen(controller, ambiguous):
    _, snapshot, source, reviewed = ambiguous
    row = open_row(controller)
    choice = controller.choose_candidate(row, "b")
    artifact = GeneratedSourceArtifact(source.source_id, source.revision, "b",
                                       zipped(("game.iso", b"fixture game")))
    return row, choice, artifact, str(uuid4())


def plan(controller, ambiguous, chosen, **changes):
    _, snapshot, source, _ = ambiguous
    _, choice, artifact, transfer_id = chosen
    kwargs = dict(staging_volume_id=STAGE, destination_volume_id=DEST)
    kwargs.update(changes)
    return controller.plan_choice(choice, snapshot, source, artifact, transfer_id, **kwargs)


def test_choice_plan_capacity_bind_and_close_preserve_exact_candidate(controller, journal, ambiguous, chosen, store):
    path, snapshot, source, _ = ambiguous
    row, choice, artifact, transfer_id = chosen
    original = path.read_bytes()
    before = journal.path.read_bytes()
    planned = plan(controller, ambiguous, chosen)
    assert planned.choice == choice and planned.preview.candidate_id == "b"
    view, evidence = capacity_fixture(planned.preview)
    capacity = controller.review_capacity(planned, snapshot, source, artifact, store, view, evidence,
        staging_volume_id=STAGE, destination_volume_id=DEST)
    assert capacity.status == "advisory_fits" and not store.outstanding
    assert journal.path.read_bytes() == before
    bound = controller.bind_planned_choice(planned, snapshot, source, artifact,
        staging_volume_id=STAGE, destination_volume_id=DEST, confirmed=True)
    assert bound.flag.transfer.transfer_id == transfer_id
    assert bound.flag.transfer.candidate_id == "b" and bound.flag.transfer.planned_intent == planned.preview.planned_intent
    assert not bound.selectable_candidate_ids and "recorded" in bound.historical_progress
    journal.record_fixture_transfer(row.flag.flag_id, row.flag.session_id, transfer_id, "progress",
        received_bytes=1, total_bytes=len(artifact.payload), expected_revision=3, development_mode=True)
    current = controller.refresh_open_search(bound)
    assert current.flag.transfer.received_bytes == 1
    closed = controller.close_saved_search(current, confirmed=True)
    assert closed.flag.status == "transferring" and closed.flag.transfer == current.flag.transfer
    assert not closed.flag.session_open and not closed.can_open
    assert path.read_bytes() == original and not store.outstanding


@pytest.mark.parametrize("change", ["revision", "candidate", "pending", "forged_choice", "route", "unconfirmed"])
def test_plan_and_bind_fail_closed_when_choice_changes(controller, journal, ambiguous, chosen, change):
    path, snapshot, source, _ = ambiguous
    row, choice, artifact, transfer_id = chosen
    planned = plan(controller, ambiguous, chosen)
    before = journal.path.read_bytes()
    kwargs = dict(staging_volume_id=STAGE, destination_volume_id=DEST, confirmed=True)
    if change == "revision":
        source = replace(source, revision=source.revision+1)
    elif change == "candidate":
        artifact = replace(artifact, candidate_id="a")
    elif change == "pending":
        DigitalArchive(path).mark_imported_verified(row.flag.context.version_id)
        snapshot = capture(path)
    elif change == "forged_choice":
        planned = replace(planned, choice=replace(choice, candidate=replace(choice.candidate, title="Foreign")))
    elif change == "route":
        kwargs["destination_volume_id"] = STAGE
    elif change == "unconfirmed":
        kwargs["confirmed"] = False
    with pytest.raises((ValueError, PermissionError)):
        controller.bind_planned_choice(planned, snapshot, source, artifact, **kwargs)
    assert journal.path.read_bytes() == before and state(journal).revision == 2


def test_refreshed_unique_search_needs_explicit_choice(controller, journal, ambiguous):
    row = controller.capture().rows[0]
    _, snapshot, _, old = ambiguous
    new_source = catalog(candidate("one", title="Game One"), revision=2)
    new_review = review(snapshot, row.flag.context.version_id, new_source)
    journal.refresh_fixture_review(row.flag.flag_id, new_review, snapshot, new_source,
        expected_revision=1, confirmed=True, development_mode=True)
    current = open_row(controller)
    assert current.search.selection.status == "unique_candidate"
    assert current.selectable_candidate_ids == ("one",) and current.flag.transfer is None
    assert controller.choose_candidate(current, "one").candidate.candidate_id == "one"
    assert state(journal).revision == 3


def test_identity_collision_has_no_selectable_candidate(journal, setup):
    path, _, vid, *_ = setup
    snapshot = capture(path)
    source = catalog(candidate("unknown-edition", title="Game One", edition=None))
    reviewed = review(snapshot, vid, source)
    assert reviewed.selection.status == "no_eligible_candidate"
    f = journal.flag(reviewed, snapshot, source, expected_revision=0, development_mode=True)
    controller = ManualDecisionReview(journal, development_mode=True)
    active = open_row(controller)
    assert active.flag.flag_id == f.flag_id
    assert not active.selectable_candidate_ids
    assert active.search.selection.decisions[0].status == "ambiguous_identity"
    with pytest.raises(ValueError, match="eligible candidate"):
        controller.choose_candidate(active, "unknown-edition")
