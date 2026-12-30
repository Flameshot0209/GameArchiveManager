"""Read-only bridge between scoped editor decisions and title recommendations.

The PR3 engine deliberately accepts game-wide alias strings. Console-scoped
aliases must not be flattened into that input. This adapter passes only global
aliases to the engine and adds explicit review-only conflicts when scoped names
overlap identities on that console (or another alias claiming that console).
It never renames, merges, transfers a version, or persists a decision.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path

from .title_identity import game_title_keys
from .title_recommendations import (
    GameEvidence, VersionEvidence, TitleRecommendation, scan_titles,
    KEEP_SEPARATE, REVIEW_LATER,
)


@dataclass(frozen=True)
class DeferredContext:
    game_ids: tuple[str, ...]
    kind: str
    evidence_signature: str
    reason: str
    created_at: str
    decision_id: str


@dataclass(frozen=True)
class ReconciliationItem:
    recommendation: TitleRecommendation
    evidence_signature: str
    deferred_reason: str = ""
    deferred_at: str = ""

    @property
    def game_ids(self):
        return self.recommendation.game_ids

    @property
    def games(self):
        return self.recommendation.games

    @property
    def kind(self):
        return self.recommendation.kind

    @property
    def proposed_title(self):
        return self.recommendation.proposed_title

    @property
    def reason(self):
        return self.recommendation.reason

    @property
    def requires_confirmation(self):
        return True


@dataclass(frozen=True)
class ReconciliationReport:
    recommendations: tuple[ReconciliationItem, ...]
    deferred: tuple[ReconciliationItem, ...]
    incomplete_game_ids: tuple[str, ...]
    compared_pairs: int
    game_count: int
    saved_deferred: tuple[DeferredContext, ...] = ()
    obsolete_deferred: tuple[DeferredContext, ...] = ()

    @property
    def complete(self):
        """No selected candidate was truncated; not exhaustive title accuracy."""
        return not self.incomplete_game_ids


def _norm(text: str) -> str:
    return " ".join(text.casefold().split())


def _text(value, label, *, blank=False):
    if not isinstance(value, str):
        raise TypeError(f"{label} must be text")
    if not blank and not value.strip():
        raise ValueError(f"{label} must not be blank")
    return value


def _records(value, label):
    if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
        raise TypeError(f"{label} must be an iterable of records")
    return value


def _copy_snapshot(snapshot):
    """Copy only the public reader evidence; reject unstable/duplicate IDs."""
    result, game_ids, version_ids = [], set(), set()
    for item in _records(snapshot, "snapshot"):
        if not isinstance(item, Mapping):
            raise TypeError("Each game must be a mapping")
        gid = _text(item.get("id"), "game ID")
        if gid.strip() != gid or gid in game_ids:
            raise ValueError("Game IDs must be unique and have no surrounding whitespace")
        game_ids.add(gid)
        versions = []
        for version in _records(item.get("versions", ()), "versions"):
            if not isinstance(version, Mapping):
                raise TypeError("Each version must be a mapping")
            vid = _text(version.get("id"), "version ID")
            if vid.strip() != vid or vid in version_ids:
                raise ValueError("Version IDs must be unique and have no surrounding whitespace")
            version_ids.add(vid)
            versions.append({"id": vid, "platform": _text(version.get("platform"), "platform"),
                             "edition": _text(version.get("edition", ""), "edition", blank=True)})
        result.append({"id": gid, "title": _text(item.get("title"), "title"),
                       "versions": tuple(sorted(versions, key=lambda v: v["id"]))})
    return tuple(sorted(result, key=lambda g: g["id"]))


def _scoped_aliases(value, game_ids):
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise TypeError("scoped_aliases must map game IDs to (title, console) records")
    result = {}
    for gid, records in value.items():
        if gid not in game_ids:
            raise ValueError(f"Alias references unknown game ID: {gid}")
        names = set()
        for record in _records(records, "aliases"):
            pair = tuple(_records(record, "scoped alias"))
            if len(pair) != 2:
                raise ValueError("A scoped alias requires title and console")
            name = _text(pair[0], "alias title")
            scope = _text(pair[1], "alias console", blank=True)
            names.add((name, scope))
        result[gid] = tuple(sorted(names))
    return result


def evidence_signature(recommendation: TitleRecommendation, scoped_aliases=None) -> str:
    """Stable relevant evidence, independent of ordering/ownership/archive state.

    Exact original text, version IDs/platforms/editions and scoped aliases are
    included. A changed name, version or accepted alias resurfaces a deferred
    suggestion. Changes to copy counts or file verification do not dismiss it.
    """
    aliases = scoped_aliases or {}
    payload = {
        "policy": "gam-title-reconciliation-v1",
        "kind": recommendation.kind,
        "proposed_title": recommendation.proposed_title,
        "games": [
            {"id": game.game_id, "title": game.title,
             "versions": sorted((v.version_id, v.platform, v.edition) for v in game.versions),
             "aliases": sorted(aliases.get(game.game_id, ()))}
            for game in sorted(recommendation.games, key=lambda g: g.game_id)
        ],
    }
    return sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":")).encode("utf-8")).hexdigest()


def _deferred_records(records, game_ids):
    result = []
    for record in _records(records, "deferred"):
        ids = tuple(sorted(_records(record.game_ids, "deferred game IDs")))
        if not ids or len(ids) != len(set(ids)) or not set(ids) <= game_ids:
            raise ValueError("Deferred decision references invalid game IDs")
        kind = _text(record.kind, "deferred kind")
        signature = _text(record.evidence_signature, "deferred evidence signature")
        result.append(DeferredContext(ids, kind, signature,
                                      _text(record.reason, "deferred reason", blank=True),
                                      _text(record.created_at, "deferred time", blank=True),
                                      _text(getattr(record, "decision_id", ""), "deferred ID", blank=True)))
    return tuple(sorted(result, key=lambda r: (r.game_ids, r.kind, r.evidence_signature, r.decision_id)))


def scan_reconciliation(snapshot, *, scoped_aliases=None, confirmed_separate=(),
                        deferred=(), max_candidates=300, max_comparisons=20000):
    """Return actionable and visible deferred recommendations without I/O.

    Scoped aliases produce exact overlap review, not fuzzy identity or automatic
    association. Canonical/global-alias suggestions remain the PR3 engine's
    conservative recommendations. Limits are shared between engine and scoped
    conflict work; incomplete results stay explicit. Saved deferred evidence is
    retained even when a proposal changes or disappears.
    """
    for value, name in ((max_candidates, "max_candidates"), (max_comparisons, "max_comparisons")):
        if type(value) is not int or value < 1:
            raise ValueError(f"{name} must be a positive integer")
    snapshot = _copy_snapshot(snapshot)
    by_id = {g["id"]: g for g in snapshot}
    aliases = _scoped_aliases(scoped_aliases, set(by_id))
    separate = []
    for pair in _records(confirmed_separate, "confirmed_separate"):
        pair = tuple(_records(pair, "separate pair"))
        if len(pair) != 2 or pair[0] == pair[1] or not set(pair) <= set(by_id):
            raise ValueError("A separate decision needs two distinct existing game IDs")
        separate.append(tuple(sorted(pair)))
    separate = frozenset(separate)
    saved = _deferred_records(deferred, set(by_id))
    global_aliases = {gid: tuple(name for name, scope in names if not _norm(scope))
                      for gid, names in aliases.items()}
    scoped = [(gid, name, _norm(scope)) for gid, names in aliases.items()
              for name, scope in names if _norm(scope)]
    # Reserve bounded work for scoped aliases rather than silently ignoring them
    # when the engine consumes its full fuzzy-comparison budget.
    engine_budget = max_comparisons if not scoped else max(1, max_comparisons // 2)
    scoped_budget = max_comparisons - engine_budget
    base = scan_titles(snapshot, aliases=global_aliases, confirmed_separate=separate,
                       max_candidates=max_candidates, max_comparisons=engine_budget)
    recommendations = {(r.game_ids, r.kind): r for r in base.recommendations}
    incomplete = set(base.incomplete_game_ids)
    platform_names, global_names = defaultdict(set), defaultdict(set)
    evidence = {}
    for gid, game in by_id.items():
        platforms = tuple(v["platform"] for v in game["versions"])
        canonical = game_title_keys(game["title"], platforms)
        for platform in platforms:
            for key in canonical:
                platform_names[(_norm(platform), key)].add(gid)
        for name in global_aliases.get(gid, ()):
            for key in game_title_keys(name, platforms):
                global_names[key].add(gid)
        evidence[gid] = GameEvidence(gid, game["title"], tuple(
            VersionEvidence(v["id"], v["platform"], v["edition"]) for v in game["versions"]))
    for gid, name, scope in scoped:
        for key in game_title_keys(name, (scope,)):
            platform_names[(scope, key)].add(gid)
    candidates = defaultdict(set)
    for gid, name, scope in scoped:
        for key in game_title_keys(name, (scope,)):
            candidates[gid].update(platform_names[(scope, key)] | global_names[key])
        candidates[gid].discard(gid)
        candidates[gid] = {other for other in candidates[gid]
                           if tuple(sorted((gid, other))) not in separate}
    pairs = set()
    for gid, others in candidates.items():
        if len(others) > max_candidates:
            incomplete.update(others | {gid})
            continue
        pairs.update(tuple(sorted((gid, other))) for other in others)
    used = 0
    for left, right in sorted(pairs):
        if used >= scoped_budget:
            incomplete.update((left, right))
            continue
        used += 1
        games = evidence[left], evidence[right]
        # An alias claim is ambiguity evidence, never permission to rename or
        # attach an existing console version. Prefer it over a weaker pair hint.
        for key in tuple(recommendations):
            if key[0] == (left, right):
                del recommendations[key]
        recommendation = TitleRecommendation(
            "alias_conflict", games, None,
            "A console-scoped accepted alias overlaps another identity on that console; review the owners explicitly.",
            (KEEP_SEPARATE, REVIEW_LATER),
        )
        recommendations[(recommendation.game_ids, recommendation.kind)] = recommendation
    active, waiting, matched = [], [], set()
    decisions = {(r.game_ids, r.kind, r.evidence_signature): r for r in saved}
    for recommendation in sorted(recommendations.values(), key=lambda r: (r.game_ids, r.kind, r.proposed_title or "")):
        signature = evidence_signature(recommendation, aliases)
        key = recommendation.game_ids, recommendation.kind, signature
        decision = decisions.get(key)
        if decision is None:
            active.append(ReconciliationItem(recommendation, signature))
        else:
            waiting.append(ReconciliationItem(recommendation, signature, decision.reason, decision.created_at))
            matched.add(key)
    obsolete = tuple(r for r in saved if (r.game_ids, r.kind, r.evidence_signature) not in matched)
    return ReconciliationReport(tuple(active), tuple(waiting), tuple(sorted(incomplete)),
                                base.compared_pairs + used, len(snapshot), saved, obsolete)


def scan_library_titles(database_path, *, max_candidates=300, max_comparisons=20000):
    """Read one consistent library/editor snapshot; never initialize or write."""
    # Local import keeps the pure adapter usable independently of the writer.
    from .editor_rename import LibraryTitleEditor
    path = Path(database_path).expanduser().resolve()
    service = LibraryTitleEditor(path, path.parent)
    snapshot, aliases, separate, deferred = service.recommendation_context()
    return scan_reconciliation(snapshot, scoped_aliases=aliases, confirmed_separate=separate,
                               deferred=deferred, max_candidates=max_candidates,
                               max_comparisons=max_comparisons)
