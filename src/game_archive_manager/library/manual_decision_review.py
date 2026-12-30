"""Typed saved-search review and explicit generated-fixture choice controller.

Restore the exact persisted search without contacting a source. All displayed
records are historical, not live downloads. Choosing a candidate is read-only;
fixture planning/confirmation must revalidate the same search and session.
No browser, storage admission, real files, transport, dispatch or production use.
"""
from dataclasses import dataclass
import json

from .archive_matching import VersionName
from .decision_journal import (DecisionFlag, DecisionJournal, FixtureTransferPreview)
from .source_adapter import SourceQuery, SourceSearchResult, review_fixture_source
from .source_selection import CandidateDecision, SourceCandidate, SourcePolicy, SourceRequest, SourceSelection


def _dev(value):
    if value is not True:
        raise PermissionError("Explicit development-only saved-search review required.")


def _candidate(raw):
    return SourceCandidate(**{**raw, "languages": tuple(raw["languages"]),
                              "output_formats": tuple(raw["output_formats"])})


@dataclass(frozen=True)
class SavedSearchEvidence:
    target: VersionName
    result: SourceSearchResult
    selection: SourceSelection


def _saved_search(flag):
    # The journal has already replayed and validated the canonical context.
    # Decode its actual historical rows, not a fresh request or a guessed match.
    data = json.loads(flag.context.evidence_json)
    raw_query, raw_selection = data["query"], data["selection"]
    request = SourceRequest(**raw_query["request"])
    raw_policy = raw_selection["policy"]
    policy = SourcePolicy(**{**raw_policy,
        "language_priority": tuple(raw_policy["language_priority"]),
        "region_priority": tuple(raw_policy["region_priority"]),
        "archive_formats": tuple(raw_policy["archive_formats"]),
        "output_combinations": tuple(tuple(v) for v in raw_policy["output_combinations"])})
    query = SourceQuery(raw_query["source_id"], raw_query["platform"], request,
                        tuple(raw_query["title_keys"]))
    decisions = tuple(CandidateDecision(_candidate(row["candidate"]), row["status"],
        None if row["rank"] is None else tuple(row["rank"]),
        tuple(row["matched_version_ids"]), tuple(row["matched_package_ids"]))
        for row in raw_selection["decisions"])
    # Search result order is canonical candidate-ID order. Retain the distinct
    # selection decision order exactly as persisted by the selection engine.
    candidates = tuple(sorted((row.candidate for row in decisions), key=lambda c: c.candidate_id))
    recommended = (None if raw_selection["recommended"] is None
                   else _candidate(raw_selection["recommended"]))
    result = SourceSearchResult(query, data["source_revision"], candidates,
                                data["console_rows_examined"])
    selection = SourceSelection(request, policy, raw_selection["status"], decisions, recommended)
    return SavedSearchEvidence(VersionName(**data["target"]), result, selection)


@dataclass(frozen=True)
class DecisionReviewRow:
    store_id: str
    revision: int
    flag: DecisionFlag
    search: SavedSearchEvidence

    @property
    def can_open(self):
        return (not self.flag.session_open and self.flag.status in
                ("needs_review", "deferred", "cancelled", "failed"))

    @property
    def selectable_candidate_ids(self):
        if self.flag.status != "review_open" or not self.flag.session_open:
            return ()
        return tuple(row.candidate.candidate_id for row in self.search.selection.decisions
                     if row.status == "eligible")

    @property
    def historical_progress(self):
        transfer = self.flag.transfer
        if transfer is None:
            return "No recorded transfer"
        if transfer.total_bytes is None:
            progress = f"{transfer.received_bytes} bytes recorded; total unknown"
        else:
            total_kind = "planned bytes" if transfer.planned_intent is not None else "bytes"
            progress = (f"{transfer.received_bytes} of {transfer.total_bytes} {total_kind} recorded "
                        f"({transfer.percent:.1f}%)")
        stream = transfer.stream
        if stream is None:
            return progress
        if stream.last_signal is None:
            return progress + "; fixture stream registered (no signal recorded)"
        return (progress + f"; fixture signal {stream.last_sequence}: "
                + stream.last_signal.action)


@dataclass(frozen=True)
class DecisionReviewView:
    store_id: str
    revision: int
    rows: tuple[DecisionReviewRow, ...]


@dataclass(frozen=True)
class ManualCandidateChoice:
    row: DecisionReviewRow
    candidate: SourceCandidate


@dataclass(frozen=True)
class PlannedManualChoice:
    choice: ManualCandidateChoice
    preview: FixtureTransferPreview


class ManualDecisionReview:
    """Development-only adapter for a real generated DecisionJournal instance.

    Views carry exact store/revision/flag/session evidence. Stale actions fail
    closed, and reopening never calls a new search. The caller explicitly
    refreshes a displayed session before attempting another write.
    """
    def __init__(self, journal, *, development_mode=False):
        _dev(development_mode)
        if type(journal) is not DecisionJournal:
            raise ValueError("Exact development decision journal required.")
        self._journal = journal

    def _row(self, revision, flag):
        return DecisionReviewRow(self._journal.store_id, revision, flag, _saved_search(flag))

    def capture(self):
        state = self._journal.snapshot(development_mode=True)
        rows = tuple(sorted((self._row(state.revision, f) for f in state.flags),
            key=lambda row: (row.search.target.title.casefold(), row.flag.context.version_id)))
        return DecisionReviewView(self._journal.store_id, state.revision, rows)

    def _current(self, row):
        if type(row) is not DecisionReviewRow or row.store_id != self._journal.store_id:
            raise ValueError("Exact review row from this journal required.")
        current = next((r for r in self.capture().rows if r.flag.flag_id == row.flag.flag_id), None)
        if current != row:
            raise ValueError("Saved review changed; refresh before acting.")
        return current

    def open_saved_search(self, row, *, confirmed=False):
        if confirmed is not True:
            raise PermissionError("Explicit open saved-search action required.")
        current = self._current(row)
        if not current.can_open:
            raise ValueError("Saved review is not available to open.")
        flag = self._journal.open_review(current.flag.flag_id,
            expected_revision=current.revision, confirmed=True, development_mode=True)
        return self._row(current.revision + 1, flag)

    def refresh_open_search(self, row):
        if (type(row) is not DecisionReviewRow or row.store_id != self._journal.store_id
                or not row.flag.session_open or row.flag.session_id is None):
            raise ValueError("Exact previously opened review session required.")
        current = next((r for r in self.capture().rows if r.flag.flag_id == row.flag.flag_id), None)
        # A superseded/recovered session is not another window we may adopt.
        if (current is None or not current.flag.session_open
                or current.flag.session_id != row.flag.session_id
                or current.search != row.search):
            raise ValueError("Saved review session was closed or superseded; reopen explicitly.")
        return current

    def close_saved_search(self, row, *, confirmed=False):
        if confirmed is not True:
            raise PermissionError("Explicit close saved-search action required.")
        current = self._current(row)
        if not current.flag.session_open or current.flag.session_id is None:
            raise ValueError("Exact open decision session required.")
        flag = self._journal.close_review(current.flag.flag_id, current.flag.session_id,
            expected_revision=current.revision, development_mode=True)
        return self._row(current.revision + 1, flag)

    def choose_candidate(self, row, candidate_id):
        """Record no event; a click is a proposed choice, not a transfer start."""
        current = self._current(row)
        if candidate_id not in current.selectable_candidate_ids:
            raise ValueError("Explicit eligible candidate from the open review required.")
        candidate = next(d.candidate for d in current.search.selection.decisions
                         if d.candidate.candidate_id == candidate_id)
        return ManualCandidateChoice(current, candidate)

    def _fresh_choice(self, choice, pending, catalog):
        if type(choice) is not ManualCandidateChoice or type(choice.candidate) is not SourceCandidate:
            raise ValueError("Exact manual candidate choice required.")
        current = self.choose_candidate(choice.row, choice.candidate.candidate_id)
        if current != choice:
            raise ValueError("Saved manual candidate evidence changed.")
        saved = current.row.search
        # Revalidate only when acting. Reopening alone did not run a search.
        reviewed = review_fixture_source(pending, saved.selection.request,
            saved.selection.policy, catalog, development_mode=True)
        if reviewed.result != saved.result or reviewed.selection != saved.selection:
            raise ValueError("Source search or selection changed; explicit saved-search refresh required.")
        return reviewed

    def plan_choice(self, choice, pending, catalog, artifact, transfer_id, *,
                    staging_volume_id, destination_volume_id):
        reviewed = self._fresh_choice(choice, pending, catalog)
        row = choice.row
        preview = self._journal.preview_fixture_transfer(row.flag.flag_id, row.flag.session_id,
            transfer_id, choice.candidate.candidate_id, reviewed, pending, catalog, artifact,
            staging_volume_id=staging_volume_id, destination_volume_id=destination_volume_id,
            expected_revision=row.revision, development_mode=True)
        return PlannedManualChoice(choice, preview)

    def _review_plan(self, planned, pending, catalog):
        if (type(planned) is not PlannedManualChoice
                or type(planned.preview) is not FixtureTransferPreview):
            raise ValueError("Exact manual transfer plan required.")
        reviewed = self._fresh_choice(planned.choice, pending, catalog)
        row = planned.choice.row
        if (planned.preview.flag_id != row.flag.flag_id
                or planned.preview.session_id != row.flag.session_id
                or planned.preview.candidate_id != planned.choice.candidate.candidate_id
                or planned.preview.decision_revision != row.revision
                or planned.preview.decision_store_id != row.store_id):
            raise ValueError("Manual transfer plan belongs to a different choice or session.")
        return reviewed

    def review_capacity(self, planned, pending, catalog, artifact, reservations, view, evidence, *,
                        staging_volume_id, destination_volume_id):
        reviewed = self._review_plan(planned, pending, catalog)
        return self._journal.review_fixture_transfer_capacity(planned.preview, reviewed,
            pending, catalog, artifact, reservations, view, evidence,
            staging_volume_id=staging_volume_id, destination_volume_id=destination_volume_id,
            development_mode=True)

    def bind_planned_choice(self, planned, pending, catalog, artifact, *,
                            staging_volume_id, destination_volume_id, confirmed=False,
                            register_stream=False):
        """Confirm synthetic event binding (optionally atomic stream registration); no I/O."""
        if confirmed is not True:
            raise PermissionError("Explicit generated transfer plan confirmation required.")
        reviewed = self._review_plan(planned, pending, catalog)
        flag = self._journal.bind_planned_fixture_transfer(planned.preview, reviewed,
            pending, catalog, artifact, staging_volume_id=staging_volume_id,
            destination_volume_id=destination_volume_id, confirmed=True,
            register_stream=register_stream, development_mode=True)
        return self._row(planned.preview.decision_revision + (2 if register_stream else 1), flag)

    def attach_fixture_stream(self, row, *, confirmed=False):
        """Explicit generated callback registration on an exact bound review row."""
        if confirmed is not True:
            raise PermissionError("Explicit fixture stream attachment required.")
        current = self._current(row)
        if current.flag.transfer is None or current.flag.session_id is None:
            raise ValueError("Exact bound fixture transfer required for stream attachment.")
        flag = self._journal.attach_fixture_stream(current.flag.flag_id, current.flag.session_id,
            current.flag.transfer.transfer_id, expected_revision=current.revision,
            confirmed=True, development_mode=True)
        return self._row(current.revision + 1, flag)
