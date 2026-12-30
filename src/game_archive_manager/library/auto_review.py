"""Conservative, read-only automatic triage of a prepared spreadsheet import.

This module NEVER writes to a game library or approves an import. It compares a
PreparedImport to a caller-supplied *snapshot* of existing game versions, and
separately compares rows within the incoming file. It only recommends a bulk
Create-New action for rows that are clean and have no detected title conflicts.

Output is advisory; the ImportExecutionDraft and transactional importer remain
the final authority for decisions, confirmation, backup, and revalidation.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
import unicodedata
from typing import Mapping, Sequence

from .import_mapping import PreparedImport, PreparedGameRow, prepare_import
from .import_intelligence_rules import title_relation
from .title_identity import game_title_keys, title_key
from .title_aliases import alias_matches, validate_alias_snapshot

# Stable machine-readable categories for the future UI, not approval actions.
NEW_GAME = "new_game"
EXACT_VERSION = "exact_version"
OTHER_PLATFORM = "other_platform"
SIMILAR_TITLE = "similar_title"
SOURCE_REVIEW = "source_review"

# Never classify editions as identical based on fuzzy title similarity.
_EDITION_WORDS = {"remaster", "remastered", "remake", "royal", "reload", "redux",
                  "deluxe", "definitive", "ultimate", "anniversary", "enhanced",
                  "edition", "complete", "collection", "hd", "goty"}
_COMMON = {"the", "a", "an", "of", "and", "for", "with", "in", "on"}
_WORD = re.compile(r"[^\w]+", re.UNICODE)


def _key(value: str) -> str:
    text = unicodedata.normalize("NFKC", value).casefold().strip()
    text = text.replace("&", " and ").replace("’", "").replace("'", "")
    return " ".join(_WORD.sub(" ", text).split())


def _tokens(key: str) -> frozenset[str]:
    return frozenset(w for w in key.split() if w not in _COMMON and len(w) >= 3)


def _near(a: str, b: str) -> bool:
    """Only match genuinely ambiguous variants; preserve distinct sequels."""
    if not a or not b or a == b:
        return False
    if a.removeprefix("the ") == b.removeprefix("the "):
        return True
    if not (_tokens(a) & _tokens(b)):
        return False
    return title_relation(a, b) == "possible_match"


@dataclass(frozen=True)
class RowRecommendation:
    source_row: int
    title: str
    platform: str
    category: str
    recommendation: str
    explanation: str
    candidate_game_ids: tuple[str, ...] = ()
    candidate_version_ids: tuple[str, ...] = ()
    related_source_rows: tuple[int, ...] = ()


@dataclass(frozen=True)
class AutoReviewReport:
    source_sha256: str
    worksheet: str
    rows: tuple[RowRecommendation, ...]
    existing_version_count: int
    truncated_similarity_rows: tuple[int, ...] = ()

    def count(self, category: str) -> int:
        return sum(item.category == category for item in self.rows)

    @property
    def safe_new_rows(self) -> tuple[int, ...]:
        """Eligible for *subsequent explicit* bulk Create-New approval only."""
        return tuple(item.source_row for item in self.rows
                     if item.category == NEW_GAME and item.recommendation == "create_game")

    @property
    def requires_attention(self) -> tuple[RowRecommendation, ...]:
        return tuple(item for item in self.rows if item.category != NEW_GAME)

    def summary(self) -> dict[str, int]:
        counts = Counter(item.category for item in self.rows)
        return {"total": len(self.rows), "safe_new": len(self.safe_new_rows),
                "exact_version": counts[EXACT_VERSION],
                "other_platform": counts[OTHER_PLATFORM],
                "similar_title": counts[SIMILAR_TITLE],
                "source_review": counts[SOURCE_REVIEW]}


def _can_create_new(row: PreparedGameRow) -> bool:
    """Mirror the public ImportReviewSession.can_create approval boundary.

    Deliberately independent of transactional imports or the GUI. Final drafts
    must repeat their own validation; this is only a suggestion.
    """
    return (row.resolution == "proposed_new"
            and row.archival_intent in ("pending", "imported_verified")
            and bool(row.title_or_package.strip())
            and bool(row.platform.strip())
            and not row.candidate_game_ids and not row.warnings)


def _existing_snapshot(versions: Sequence[Mapping[str, str]]) -> list[dict[str, str]]:
    validated = []
    known = set()
    for entry in versions:
        if not isinstance(entry, Mapping):
            raise TypeError("Every existing version must be a mapping")
        values = {}
        for field in ("game_id", "title", "platform"):
            value = entry.get(field)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Existing version lacks a valid {field}")
            values[field] = value.strip()
        version_id = entry.get("version_id", "")
        if not isinstance(version_id, str):
            raise ValueError("Existing version_id must be text")
        values["version_id"] = version_id.strip()
        marker = (values["game_id"], values["version_id"],
                  _key(values["title"]), _key(values["platform"]))
        if marker in known:
            raise ValueError("Duplicate entry in existing-version snapshot")
        known.add(marker)
        values["title_key"] = _key(values["title"])
        values["platform_key"] = _key(values["platform"])
        validated.append(values)
    return validated


def existing_versions_from_grid(games: Sequence[Mapping]) -> tuple[dict[str, str], ...]:
    """Convert an existing LibraryGridAdapter.load() snapshot into match inputs."""
    result = []
    for game in games:
        for version in game["versions"]:
            result.append({"game_id": game["id"], "title": game["title"],
                           "platform": version["platform"], "version_id": version["id"]})
    return tuple(result)


def classify_import(plan: PreparedImport, *,
                    existing_versions: Sequence[Mapping[str, str]],
                    existing_aliases: Sequence[Mapping[str, str]] = (),
                    max_similarity_candidates: int = 300) -> AutoReviewReport:
    """Classify a whole import without changing it or writing to the library.

    existing_versions is REQUIRED and should represent a known snapshot (an
    explicitly empty list means an empty library). Similarity search is bounded:
    rows with too many possible candidates are flagged for review, never bulk
    approved. Each row is assessed against *all* source rows, not just earlier
    rows, so two duplicate source rows cannot both be bulk-approved.
    """
    if not isinstance(plan, PreparedImport):
        raise TypeError("Expected PreparedImport")
    if existing_versions is None:
        raise ValueError("Provide an explicit existing-version snapshot")
    if type(max_similarity_candidates) is not int or max_similarity_candidates < 1:
        raise ValueError("max_similarity_candidates must be a positive integer")
    existing = _existing_snapshot(existing_versions)
    aliases = validate_alias_snapshot(existing_aliases, {item['game_id'] for item in existing})
    alias_consoles = {}
    for item in existing:
        alias_consoles.setdefault(item['game_id'], []).append(item['platform'])
    if len({row.source_row for row in plan.rows}) != len(plan.rows):
        raise ValueError("Import contains duplicate source row numbers")

    # All comparisons are from immutable views of caller inputs.
    title_index: dict[str, list[tuple[str, int, dict | None]]] = defaultdict(list)
    identity_index: dict[str, list[tuple[str, int, dict | None]]] = defaultdict(list)
    token_index: dict[str, set[tuple[str, int]]] = defaultdict(set)
    sources: dict[int, dict] = {}
    for idx, row in enumerate(plan.rows):
        key = _key(row.title_or_package)
        platform = _key(row.platform)
        sources[idx] = {"row": row, "title_key": key, "platform_key": platform}
        identity = title_key(row.title_or_package, row.platform)
        if identity:
            identity_index[identity].append(("source", idx, None))
        if key:
            title_index[key].append(("source", idx, None))
            for token in _tokens(key):
                token_index[token].add(("source", idx))
    existing_platforms = defaultdict(list)
    for entry in existing:
        existing_platforms[(entry["game_id"], entry["title"])].append(entry["platform"])
    for idx, entry in enumerate(existing):
        for identity in game_title_keys(entry["title"], existing_platforms[(entry["game_id"], entry["title"])]):
            if identity:
                identity_index[identity].append(("library", idx, entry))
        if entry["title_key"]:
            title_index[entry["title_key"]].append(("library", idx, entry))
            for token in _tokens(entry["title_key"]):
                token_index[token].add(("library", idx))

    output = []
    truncated = []
    for idx, record in sources.items():
        row = record["row"]
        key, platform = record["title_key"], record["platform_key"]
        exact_source = []
        alt_source = []
        exact_db = []
        alt_db = []
        # Keep existing punctuation/fuzzy matching, adding only exact trusted
        # console equivalence. Deduplicate entries found through both indexes.
        identity = title_key(row.title_or_package, row.platform)
        matches = {(kind, n): (kind, n, entry)
                   for kind, n, entry in title_index.get(key, ())}
        matches.update({(kind, n): (kind, n, entry)
                        for kind, n, entry in identity_index.get(identity, ())})
        for kind, other_idx, entry in matches.values():
            if kind == "source":
                if idx == other_idx:
                    continue
                other = sources[other_idx]
                if other["platform_key"] == platform:
                    exact_source.append(other["row"].source_row)
                else:
                    alt_source.append(other["row"].source_row)
            else:
                if entry["platform_key"] == platform:
                    exact_db.append(entry)
                else:
                    alt_db.append(entry)

        candidate_game_ids = {x["game_id"] for x in exact_db + alt_db}
        candidate_game_ids.update(row.candidate_game_ids)
        candidate_version_ids = {x["version_id"] for x in exact_db if x["version_id"]}
        related = set(exact_source + alt_source)
        source_warnings = [w for w in row.warnings if not any(
            w.casefold().startswith(prefix) for prefix in (
                "possible existing game:", "more than one possible existing record;",
                "duplicate title/platform in source (first at row",
            )
        )]
        alias_candidates = {item['game_id'] for item in aliases
                            if alias_matches(item['source_title'], item['platform'], row.title_or_package, row.platform,
                                             alias_consoles.get(item['game_id'], ()))}
        if alias_candidates:
            candidate_game_ids.update(alias_candidates)
            source_warnings.append('Source alias evidence requires an explicit game/version decision')
        invalid = not (key and platform and row.archival_intent in
                       ("pending", "imported_verified")) or row.resolution == "invalid"
        unsafe = invalid or bool(source_warnings)
        # A mapping-level candidate ID which is absent from the supplied
        # snapshot is not an invitation to assume a new game.
        if row.candidate_game_ids and not any(
                e["game_id"] in row.candidate_game_ids for e in existing):
            unsafe = True
            source_warnings.append("Prepared import references a game missing from this snapshot")

        if unsafe:
            category, rec = SOURCE_REVIEW, "manual_review"
            explanation = ("Invalid or ambiguous source information; correct the "
                           "source or make an explicit skip/mapping decision. " +
                           "; ".join(source_warnings))
        elif exact_source or exact_db:
            category, rec = EXACT_VERSION, "review_duplicate_version"
            explanation = "Same normalized title and console exists in the library or this import. Review which version to match or skip."
        elif alt_source or alt_db:
            category, rec = OTHER_PLATFORM, "review_console_version"
            explanation = "Same normalized game title occurs on a different console. Review logical-game identity before attaching a version."
        else:
            candidate_tokens = _tokens(key)
            pool = set()
            for token in candidate_tokens:
                pool.update(token_index.get(token, ()))
            pool.discard(("source", idx))
            # This is an intentional fail-closed bound for large/ambiguous buckets.
            if len(pool) > max_similarity_candidates:
                category, rec = SIMILAR_TITLE, "manual_review"
                explanation = "Too many potential title matches for a bounded safe scan; review before approving."
                truncated.append(row.source_row)
            else:
                near_source = []
                near_db = []
                distinct_source = []
                for kind, other_idx in sorted(pool):
                    if kind == "source":
                        other = sources[other_idx]
                        if _near(key, other["title_key"]):
                            near_source.append(other["row"].source_row)
                        elif title_relation(key, other["title_key"]) in ("distinct_sequel", "distinct_title"):
                            distinct_source.append(other["row"].source_row)
                    else:
                        entry = existing[other_idx]
                        if _near(key, entry["title_key"]):
                            near_db.append(entry)
                if near_source or near_db:
                    category, rec = SIMILAR_TITLE, "manual_review"
                    explanation = "Similar but non-identical title or edition. Never merge or dismiss without review."
                    related.update(near_source)
                    candidate_game_ids.update(item["game_id"] for item in near_db)
                elif _can_create_new(row):
                    category, rec = NEW_GAME, "create_game"
                    if distinct_source:
                        explanation = ("Distinct sequel or subtitle compared with source rows "
                                       + ", ".join(str(n) for n in sorted(distinct_source))
                                       + "; separate logical game. Approval still required.")
                    else:
                        explanation = "Clean title, console, and status; no matching or similar titles found in supplied snapshots. Approval still required."
                else:
                    category, rec = SOURCE_REVIEW, "manual_review"
                    explanation = "Importer has unresolved warnings or possible matches; review manually."

        output.append(RowRecommendation(
            source_row=row.source_row, title=row.title_or_package, platform=row.platform,
            category=category, recommendation=rec, explanation=explanation,
            candidate_game_ids=tuple(sorted(candidate_game_ids)),
            candidate_version_ids=tuple(sorted(candidate_version_ids)),
            related_source_rows=tuple(sorted(related)),
        ))
    return AutoReviewReport(plan.source_sha256, plan.worksheet,
                            tuple(output), len(existing), tuple(sorted(truncated)))


def main(argv: list[str] | None = None) -> int:
    """Read-only diagnostics until the separate GUI approval milestone is built."""
    parser = argparse.ArgumentParser(description="Preview automatic game import matching (read-only)")
    parser.add_argument("source", help="CSV/XLSX checklist")
    parser.add_argument("--library", help="Existing SQLite library to compare (read-only)")
    parser.add_argument("--platform", help="Explicit platform fallback if sheet lacks a console column")
    parser.add_argument("--limit", type=int, default=25, help="Maximum rows to print (0 = all)")
    args = parser.parse_args(argv)
    if args.limit < 0:
        parser.error("--limit must be non-negative")
    try:
        existing = ()
        if args.library:
            from .grid_adapter import LibraryGridAdapter
            existing = existing_versions_from_grid(LibraryGridAdapter(args.library).load())
        plan = prepare_import(args.source, platform_fallback=args.platform,
                              existing_versions=existing)
        report = classify_import(plan, existing_versions=existing)
        risky = report.requires_attention
        safe = tuple(x for x in report.rows if x.category == NEW_GAME)
        shown = (risky + safe)[:args.limit or None]
        print(json.dumps({"summary": report.summary(),
                          "existing_version_count": report.existing_version_count,
                          "shown": len(shown),
                          "recommendations": [asdict(item) for item in shown]},
                         ensure_ascii=False, indent=2))
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"Auto review failed: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
