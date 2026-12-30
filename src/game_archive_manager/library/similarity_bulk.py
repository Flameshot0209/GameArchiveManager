"""Read-only eligibility for explicitly approving similar incoming titles separately.

This does NOT merge games, infer versions, verify hashes, change source files or
write databases. Only source-to-source fuzzy similarity may be overridden; a
potential match to an existing Master Library record remains a manual decision.
"""
from __future__ import annotations

from collections import Counter, defaultdict
import re
import unicodedata
from typing import Mapping, Iterable

from .auto_review import AutoReviewReport, SIMILAR_TITLE
from .import_mapping import PreparedImport
from .title_identity import logical_title


def _key(value: str) -> str:
    value = unicodedata.normalize('NFKC', value).casefold()
    return ' '.join(re.sub(r'[^\w]+', ' ', value).split())


def eligible_source_similarity_rows(
    plan: PreparedImport,
    report: AutoReviewReport,
    decisions: Mapping[int, object],
    *,
    existing_games: Iterable[Mapping] = (),
) -> tuple[int, ...]:
    """Select clean unapproved rows flagged ONLY for source-title similarity.

    Excludes questionable packages/statuses, existing-library candidates,
    same-title/console duplicates, manually conflicted source identity groups,
    normalized collisions with existing library titles, truncated similarity
    searches, and anything already decided. Final GUI and transaction
    validation must still recheck.
    """
    if not isinstance(plan, PreparedImport) or not isinstance(report, AutoReviewReport):
        raise TypeError('Expected prepared import and matching AutoReviewReport')
    if report.source_sha256 != plan.source_sha256 or report.worksheet != plan.worksheet:
        raise ValueError('Review is outdated; scan this spreadsheet again')
    source_rows = {row.source_row: row for row in plan.rows}
    if len(source_rows) != len(plan.rows):
        raise ValueError('Duplicate source row identifiers')
    if {r.source_row for r in report.rows} != set(source_rows):
        raise ValueError('Review does not cover the same import rows')
    pairs = Counter((_key(logical_title(row.title_or_package, row.platform)),
                     _key(row.platform)) for row in plan.rows)

    # A matching title already in the Master Library is NOT source-only
    # similarity, even when the spreadsheet has a removable console suffix.
    # The caller must supply its live database snapshot here; the pure helper
    # does not access SQLite itself.
    existing_titles = set()
    for game in existing_games:
        title = str(game['title'])
        existing_titles.add(_key(title))
        for version in game.get('versions', ()):
            existing_titles.add(_key(logical_title(title, str(version['platform']))))

    # One source row may have been intentionally skipped/matched while its
    # title-equivalent sibling uses another console. Never approve that sibling
    # through fuzzy-title fallback after console grouping refused the pair.
    identity_members = defaultdict(list)
    for row in plan.rows:
        canonical = _key(logical_title(row.title_or_package, row.platform))
        if canonical:
            identity_members[canonical].append(row.source_row)

    def incompatible_decision(decision: object) -> bool:
        if decision is None:
            return False
        action = decision if isinstance(decision, str) else getattr(decision, 'action', None)
        return action != 'create_game' or bool(getattr(decision, 'allow_duplicate', False))

    protected_source_identities = {
        key for key, members in identity_members.items()
        if len(members) > 1 and
        any(incompatible_decision(decisions.get(n)) for n in members)
    }
    truncated = set(report.truncated_similarity_rows)
    eligible = []
    for item in report.rows:
        if item.category != SIMILAR_TITLE or item.source_row in truncated:
            continue
        if decisions.get(item.source_row) is not None:
            continue
        if item.candidate_game_ids or item.candidate_version_ids:
            continue  # Possible match to existing library; never batch-create.
        row = source_rows[item.source_row]
        canonical = _key(logical_title(row.title_or_package, row.platform))
        if canonical in existing_titles or canonical in protected_source_identities:
            continue  # Existing library or manually altered identity group.
        if (row.resolution != 'proposed_new' or row.warnings or
            row.candidate_game_ids or not row.title_or_package.strip() or
            not row.platform.strip() or
            row.archival_intent not in ('pending', 'imported_verified')):
            continue
        try:
            count = int((row.covered_count or '1').strip())
        except (ValueError, TypeError):
            continue
        if count != 1:
            continue  # Not an ordinary one-game source row.
        if pairs[(canonical, _key(row.platform))] != 1:
            continue
        eligible.append(item.source_row)
    return tuple(eligible)
