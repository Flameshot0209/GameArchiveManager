"""Read-only title recommendations from an existing library snapshot.

This module consumes the public LibraryGridAdapter snapshot shape. It never
opens a database, probes an archive, changes a title, or executes a decision.
Aliases and confirmed separate-game pairs are caller-supplied context; storing
those decisions and integrating an editor or post-scan GUI are separate work.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import re
import unicodedata

from .import_intelligence_rules import title_relation
from .title_identity import game_title_keys, logical_title, version_key

RENAME_OR_ALIAS = "rename_or_alias"
SAME_GAME_ADD_VERSION = "same_game_add_version"
KEEP_SEPARATE = "keep_separate"
REVIEW_LATER = "review_later"

_WORDS = re.compile(r"[^\w]+", re.UNICODE)
_COMMON = frozenset({"the", "a", "an", "of", "and", "for", "with", "in", "on"})


@dataclass(frozen=True)
class VersionEvidence:
    version_id: str
    platform: str
    edition: str


@dataclass(frozen=True)
class GameEvidence:
    game_id: str
    title: str
    versions: tuple[VersionEvidence, ...]


@dataclass(frozen=True)
class TitleRecommendation:
    kind: str
    games: tuple[GameEvidence, ...]
    proposed_title: str | None
    reason: str
    actions: tuple[str, ...]

    @property
    def game_ids(self) -> tuple[str, ...]:
        return tuple(game.game_id for game in self.games)

    @property
    def requires_confirmation(self) -> bool:
        return True


@dataclass(frozen=True)
class RecommendationReport:
    recommendations: tuple[TitleRecommendation, ...]
    incomplete_game_ids: tuple[str, ...]
    compared_pairs: int
    game_count: int

    @property
    def complete(self) -> bool:
        return not self.incomplete_game_ids


def _text(value: object, label: str, *, blank: bool = False) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{label} must be text")
    if not blank and not value.strip():
        raise ValueError(f"{label} must not be blank")
    return value


def _identifier(value: object, label: str) -> str:
    result = _text(value, label)
    if result != result.strip():
        raise ValueError(f"{label} must not have surrounding whitespace")
    return result


def _items(value: object, label: str) -> Iterable:
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        raise TypeError(f"{label} must be an iterable of records")
    return value


def _snapshot(snapshot: Iterable[Mapping]) -> tuple[GameEvidence, ...]:
    games = []
    game_ids, version_ids = set(), set()
    for item in _items(snapshot, "snapshot"):
        if not isinstance(item, Mapping):
            raise TypeError("Each game must be a mapping")
        game_id = _identifier(item.get("id"), "game ID")
        if game_id in game_ids:
            raise ValueError(f"Duplicate game ID: {game_id}")
        game_ids.add(game_id)
        title = _text(item.get("title"), "game title")
        versions = []
        for version in _items(item.get("versions", ()), "versions"):
            if not isinstance(version, Mapping):
                raise TypeError("Each version must be a mapping")
            version_id = _identifier(version.get("id"), "version ID")
            if version_id in version_ids:
                raise ValueError(f"Duplicate version ID: {version_id}")
            version_ids.add(version_id)
            versions.append(VersionEvidence(
                version_id, _text(version.get("platform"), "version platform"),
                _text(version.get("edition", ""), "version edition", blank=True),
            ))
        games.append(GameEvidence(game_id, title, tuple(sorted(versions, key=lambda v: v.version_id))))
    return tuple(sorted(games, key=lambda g: g.game_id))


def _aliases(aliases: Mapping | None, game_ids: set[str]) -> dict[str, tuple[str, ...]]:
    if aliases is None:
        return {}
    if not isinstance(aliases, Mapping):
        raise TypeError("aliases must map game IDs to accepted names")
    result = {}
    for game_id, names in aliases.items():
        game_id = _identifier(game_id, "alias game ID")
        if game_id not in game_ids:
            raise ValueError(f"Alias references unknown game ID: {game_id}")
        result[game_id] = tuple(sorted({_text(name, "alias") for name in _items(names, "aliases")}))
    return result


def _separate_pairs(pairs: Iterable, game_ids: set[str]) -> frozenset[tuple[str, str]]:
    result = set()
    for pair in _items(pairs, "confirmed_separate"):
        pair = tuple(_items(pair, "separate-game pair"))
        if len(pair) != 2:
            raise ValueError("A separate-game pair requires exactly two game IDs")
        left, right = (_identifier(value, "separate game ID") for value in pair)
        if left not in game_ids or right not in game_ids:
            raise ValueError("Separate-game pair references an unknown game ID")
        if left == right:
            raise ValueError("A game cannot be confirmed separate from itself")
        result.add(tuple(sorted((left, right))))
    return frozenset(result)


def _fuzzy_key(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    value = value.replace("&", " and ").replace("’", "").replace("'", "")
    return " ".join(_WORDS.sub(" ", value).split())


def _features(names: frozenset[str]) -> frozenset[tuple[str, str]]:
    result = set()
    for name in names:
        result.add(("exact", name))
        for word in _fuzzy_key(name).split():
            if word not in _COMMON and len(word) >= 3:
                result.add(("word", word))
                if len(word) >= 4:
                    result.add(("prefix", word[:2]))
    return frozenset(result)


def _cosmetic(game: GameEvidence) -> TitleRecommendation | None:
    clean = " ".join(game.title.split())
    proposed = clean
    for version in game.versions:
        candidate = logical_title(clean, version.platform)
        if candidate != clean and candidate:
            proposed = candidate
            break
    if proposed == game.title:
        return None
    qualifier = proposed != clean
    return TitleRecommendation(
        "console_qualifier" if qualifier else "title_format", (game,), proposed,
        ("The final console qualifier matches an actual stored version; review a shorter logical title."
         if qualifier else "Review removal of surrounding or repeated whitespace; original spelling is retained."),
        (RENAME_OR_ALIAS, REVIEW_LATER),
    )


def _pair(left: GameEvidence, right: GameEvidence, primary: dict, alias_keys: dict,
          budget: int) -> tuple[TitleRecommendation | None, int, bool]:
    left_keys = primary[left.game_id] | alias_keys[left.game_id]
    right_keys = primary[right.game_id] | alias_keys[right.game_id]
    shared = left_keys & right_keys
    games = left, right
    if shared & (alias_keys[left.game_id] | alias_keys[right.game_id]):
        return TitleRecommendation(
            "alias_conflict", games, None,
            "An accepted alias overlaps another game's name or alias; do not choose an owner automatically.",
            (KEEP_SEPARATE, REVIEW_LATER),
        ), 1, False
    if shared:
        platforms_left = {version_key("", v.platform)[1] for v in left.versions}
        platforms_right = {version_key("", v.platform)[1] for v in right.versions}
        editions_left = {" ".join(v.edition.casefold().split()) for v in left.versions}
        editions_right = {" ".join(v.edition.casefold().split()) for v in right.versions}
        association = (bool(platforms_left and platforms_right) and
                       not platforms_left & platforms_right and editions_left == editions_right)
        return TitleRecommendation(
            "related_console_versions" if association else "exact_title_review", games, None,
            ("Trusted title names agree on different consoles; explicitly review whether these are versions of one game or separate adaptations."
             if association else "Trusted title names overlap, but console or edition evidence requires manual identity review."),
            ((SAME_GAME_ADD_VERSION, KEEP_SEPARATE, REVIEW_LATER) if association
             else (RENAME_OR_ALIAS, KEEP_SEPARATE, REVIEW_LATER)),
        ), 1, False
    compared = 0
    for name_left in sorted(left_keys):
        for name_right in sorted(right_keys):
            if compared >= budget:
                return None, compared, True
            compared += 1
            a, b = _fuzzy_key(name_left), _fuzzy_key(name_right)
            if a and b and (a == b or title_relation(a, b) == "possible_match"):
                return TitleRecommendation(
                    "similar_title_review", games, None,
                    "Similar spelling may indicate a typo, edition or remake; similarity does not establish the same game.",
                    (RENAME_OR_ALIAS, KEEP_SEPARATE, REVIEW_LATER),
                ), compared, False
    return None, compared, False


def scan_titles(
    snapshot: Iterable[Mapping], *, aliases: Mapping | None = None,
    confirmed_separate: Iterable = (), max_candidates: int = 300,
    max_comparisons: int = 20000,
) -> RecommendationReport:
    """Return immutable, confirmation-required suggestions without I/O.

    ``aliases`` maps stable game IDs to previously accepted alternative names.
    ``confirmed_separate`` contains unordered pairs of stable game IDs. These
    inputs are only read; this module does not persist decisions. Empty-version
    games are accepted, but provide no trusted console evidence.

    Candidate selection conservatively uses exact names, meaningful words and
    two-letter word prefixes; it can miss typos outside those buckets. Complete
    means that selected candidates were not truncated, not that all titles are
    correct. The comparison budget also bounds fuzzy work within alias-rich
    pairs. An incomplete report explicitly names affected games and must never
    be presented as a clean scan.
    Malformed, duplicate or unknown IDs fail before recommendations are returned.
    """
    for value, name in ((max_candidates, "max_candidates"), (max_comparisons, "max_comparisons")):
        if type(value) is not int or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    games = _snapshot(snapshot)
    by_id = {game.game_id: game for game in games}
    accepted_aliases = _aliases(aliases, set(by_id))
    separate = _separate_pairs(confirmed_separate, set(by_id))
    primary, alias_keys, features = {}, {}, {}
    index = defaultdict(set)
    recommendations = []
    for game in games:
        platforms = tuple(v.platform for v in game.versions)
        primary[game.game_id] = frozenset(key for key in game_title_keys(game.title, platforms) if key)
        alias_keys[game.game_id] = frozenset(
            key for name in accepted_aliases.get(game.game_id, ())
            for key in game_title_keys(name, platforms) if key
        ) - primary[game.game_id]
        features[game.game_id] = _features(primary[game.game_id] | alias_keys[game.game_id])
        for feature in features[game.game_id]:
            index[feature].add(game.game_id)
        cosmetic = _cosmetic(game)
        if cosmetic is not None:
            recommendations.append(cosmetic)
    compared = 0
    remaining = max_comparisons
    incomplete = set()
    exhausted = False
    for position, game in enumerate(games):
        candidates = set()
        for feature in features[game.game_id]:
            candidates.update(index[feature])
        candidates.discard(game.game_id)
        candidates = {other for other in candidates
                      if tuple(sorted((game.game_id, other))) not in separate}
        if len(candidates) > max_candidates:
            incomplete.update(candidates | {game.game_id})
            continue
        for other in sorted(candidates):
            if other <= game.game_id:
                continue
            if remaining <= 0:
                incomplete.update(candidates | {game.game_id})
                incomplete.update(item.game_id for item in games[position:])
                exhausted = True
                break
            compared += 1
            recommendation, used, truncated = _pair(game, by_id[other], primary, alias_keys, remaining)
            remaining -= used
            if truncated:
                incomplete.update((game.game_id, other))
            if recommendation is not None:
                recommendations.append(recommendation)
        if exhausted:
            break
    recommendations.sort(key=lambda r: (r.game_ids, r.kind, r.proposed_title or ""))
    return RecommendationReport(tuple(recommendations), tuple(sorted(incomplete)), compared, len(games))
