"""Preserve Review Later evidence without treating it as a transfer decision.

Review Later is a deferral of a specific recommendation, not a prohibition
on edits. Accept only structurally valid, signature-bound historical evidence
from the current recommendation policy. Keep Separate is independently
enforced by transfer preflight and is never overridden here.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
import sqlite3

from . import editor_storage
from .title_identity import logical_title
from .title_recommendations import GameEvidence, VersionEvidence, TitleRecommendation
from .title_reconciliation import evidence_signature


@dataclass(frozen=True)
class PreservedDeferral:
    decision_id: str
    game_ids: tuple[str, ...]
    kind: str
    evidence_signature: str
    reason: str
    created_at: str
    evidence_json: str


def _text(value, *, blank=False):
    if not isinstance(value, str) or (not blank and not value.strip()):
        raise ValueError("Invalid saved Review Later text evidence.")
    return value


def _validate(record):
    """Reconstruct only the evidence hash, never a historical edit command.

    Pair recommendations have no proposed title. Cosmetic recommendations
    use the same sorted-version evidence as the existing scanner. Refuse
    unsupported kinds and malformed or inconsistent historical snapshots.
    This is a consistency check, not cryptographic authentication.
    """
    evidence = json.loads(record.evidence_json)
    if (evidence.get("game_ids") != list(record.game_ids)
            or evidence.get("kind") != record.kind
            or evidence.get("evidence_signature") != record.evidence_signature
            or not re.fullmatch(r"[0-9a-f]{64}", record.evidence_signature)):
        raise ValueError("Saved Review Later signature or subjects are inconsistent.")
    games = []
    seen_versions = set()
    for entry in evidence["games"]:
        gid = _text(entry["id"])
        title = _text(entry["title"])
        versions = []
        for version in entry["versions"]:
            vid = _text(version["id"])
            if vid in seen_versions:
                raise ValueError("Duplicate historical version ID.")
            seen_versions.add(vid)
            versions.append(VersionEvidence(vid, _text(version["platform"]),
                                            _text(version["edition"], blank=True)))
        games.append(GameEvidence(gid, title, tuple(sorted(versions, key=lambda v: v.version_id))))
    if tuple(sorted(g.game_id for g in games)) != record.game_ids:
        raise ValueError("Saved Review Later game snapshot differs from subjects.")
    aliases = {}
    for alias in evidence["aliases"]:
        gid = _text(alias["game_id"])
        if gid not in record.game_ids:
            raise ValueError("Saved Review Later alias references an unrelated game.")
        aliases.setdefault(gid, []).append((_text(alias["title"]), _text(alias["platform"], blank=True)))
    if any(len(items) != len(set(items)) for items in aliases.values()):
        raise ValueError("Duplicate saved Review Later aliases.")
    if record.kind in {"related_console_versions", "exact_title_review", "similar_title_review", "alias_conflict"}:
        if len(games) != 2:
            raise ValueError("Saved pair recommendation needs two subjects.")
        proposed = None
    elif record.kind in {"title_format", "console_qualifier"}:
        if len(games) != 1:
            raise ValueError("Saved cosmetic recommendation needs one subject.")
        game = games[0]
        clean = " ".join(game.title.split())
        proposed = clean
        for version in game.versions:
            candidate = logical_title(clean, version.platform)
            if candidate != clean and candidate:
                proposed = candidate
                break
        kind = "console_qualifier" if proposed != clean else "title_format"
        if proposed == game.title or record.kind != kind:
            raise ValueError("Saved cosmetic recommendation is inconsistent.")
    else:
        raise ValueError("Unreviewed saved recommendation kind.")
    recommendation = TitleRecommendation(record.kind, tuple(games), proposed, "", ())
    if evidence_signature(recommendation, aliases) != record.evidence_signature:
        raise ValueError("Saved Review Later signature does not match its historical evidence.")
    return PreservedDeferral(record.decision_id, record.game_ids, record.kind,
                             record.evidence_signature, record.reason,
                             record.created_at, record.evidence_json)


def affected_deferrals(db: sqlite3.Connection, source: str, destination: str) -> tuple[PreservedDeferral, ...]:
    """Validate relevant saved evidence; neither delete nor update any row."""
    affected = {source, destination}
    result = []
    for record in editor_storage.deferred(db):
        if not affected.intersection(record.game_ids):
            continue
        try:
            result.append(_validate(record))
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ValueError(f"Saved Review Later decision {record.decision_id} requires separate evidence review: {exc}") from exc
    return tuple(result)
