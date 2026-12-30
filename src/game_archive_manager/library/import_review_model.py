"""Explicit, in-memory approval state for a *read-only* import review.

No SQLite writes, backups, downloads, filesystem scans, or imported games are
created by this module. Actual importing remains a later, separate integration.
"""
from __future__ import annotations

from dataclasses import dataclass

from .import_mapping import PreparedImport, PreparedGameRow
from .transactional_import import ImportDecision


BLOCKING_TOKENS = (
    "multi-game package", "package lists different covered games",
    "possible multi-title", "unrecognized logical game count",
)


@dataclass(frozen=True)
class ReviewSummary:
    total: int
    approved_new: int
    skipped: int
    unresolved: int
    flagged: int

    @property
    def complete(self) -> bool:
        return self.unresolved == 0


class ImportReviewSession:
    """Records explicit row-by-row *intent*; never applies it to the library."""

    def __init__(self, plan: PreparedImport):
        if not isinstance(plan, PreparedImport):
            raise TypeError("Expected a PreparedImport from the existing mapping module")
        row_numbers = [r.source_row for r in plan.rows]
        if len(row_numbers) != len(set(row_numbers)):
            raise ValueError("Import plan contains duplicate source row identifiers")
        self.plan = plan
        self._rows = {r.source_row: r for r in plan.rows}
        self._decisions: dict[int, ImportDecision] = {}

    def get_row(self, number: int) -> PreparedGameRow:
        try:
            return self._rows[number]
        except KeyError:
            raise ValueError(f"Unknown import row: {number}") from None

    @staticmethod
    def can_create(row: PreparedGameRow) -> bool:
        """Only clean, unambiguous proposed-new records may be approved here.

        Complex existing-game matching and package mapping are intentionally
        reserved for their dedicated modules. Do not silently override warnings.
        """
        return (
            row.resolution == "proposed_new"
            and row.archival_intent in ("pending", "imported_verified")
            and bool(row.title_or_package.strip())
            and bool(row.platform.strip())
            and not row.candidate_game_ids
            and not row.warnings
        )

    def approve_new(self, number: int) -> None:
        row = self.get_row(number)
        if not self.can_create(row):
            raise ValueError("This row requires separate matching/correction; it cannot be approved as a new game")
        self._decisions[number] = ImportDecision(source_row=number, action="create_game")

    def skip(self, number: int) -> None:
        self.get_row(number)
        self._decisions[number] = ImportDecision(source_row=number, action="skip")

    def reset(self, number: int) -> None:
        self.get_row(number)
        self._decisions.pop(number, None)

    def action_for(self, number: int) -> str | None:
        self.get_row(number)
        decision = self._decisions.get(number)
        return decision.action if decision else None

    def summary(self) -> ReviewSummary:
        counts = {"create_game": 0, "skip": 0}
        for decision in self._decisions.values():
            counts[decision.action] += 1
        return ReviewSummary(
            total=len(self.plan.rows),
            approved_new=counts["create_game"],
            skipped=counts["skip"],
            unresolved=len(self.plan.rows) - len(self._decisions),
            flagged=sum(1 for row in self.plan.rows if row.resolution != "proposed_new"),
        )

    def preview_decisions(self) -> tuple[ImportDecision, ...]:
        """An in-memory draft for later validation; cannot trigger any import."""
        return tuple(self._decisions[r.source_row] for r in self.plan.rows
                     if r.source_row in self._decisions)

    def complete_decisions(self) -> tuple[ImportDecision, ...]:
        if not self.summary().complete:
            raise ValueError("Every import row needs an explicit decision")
        return self.preview_decisions()
