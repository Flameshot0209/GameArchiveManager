"""Read-only, conservative display-name suggestions for unimported source rows.

No synthetic game IDs, fuzzy merges, alias writes, or database lookups. The
original source title and identity evidence remain authoritative. Suggestions
must be manually accepted in a future workflow; this module never applies any.
"""
from __future__ import annotations

from dataclasses import dataclass

from .title_identity import logical_title


@dataclass(frozen=True)
class ImportTitleSuggestion:
    source_row: int
    original_title: str
    proposed_title: str
    reason: str


def suggest_import_titles(plan, *, collection_rows=()):
    """Return source-row keyed cosmetic suggestions, never identity decisions.

    Only normalize repeated whitespace and redundant trailing console labels
    proven by the row's actual console. Never strip edition, sequel, region,
    remake or collection information, or treat similarity as identity.
    """
    excluded = set(collection_rows)
    suggestions = {}
    for row in plan.rows:
        original = row.title_or_package
        if (row.source_row in excluded or row.resolution == "invalid" or
                not original or not row.platform):
            continue
        # Multi-game source cells are not individual display-title proposals.
        if ("; " in original or " | " in original or
                (row.covered_count.isdigit() and int(row.covered_count) > 1) or
                (row.covered_games and row.covered_games.casefold() != original.casefold())):
            continue
        cleaned = " ".join(original.split())
        suggested = logical_title(cleaned, row.platform)
        if not suggested or suggested == original:
            continue
        if suggested != cleaned:
            reason = ("The final console qualifier duplicates the row's "
                      "actual console. The original source name remains preserved.")
        else:
            reason = ("Repeated whitespace can be simplified for display; "
                      "the source spelling remains preserved.")
        suggestions[row.source_row] = ImportTitleSuggestion(
            row.source_row, original, suggested, reason)
    return suggestions
