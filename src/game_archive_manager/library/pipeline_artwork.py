"""Automatic artwork stage using the current library identity and cache.

The cache's normal image validation and compare-before-write rules are reused.
The caller supplies an explicit permission policy and a current library reader.
"""
from __future__ import annotations

from hashlib import sha256
from contextlib import nullcontext
from .artwork_providers import CoverQuery
from .local_artwork_cache import _versions, _normalize


class ArtworkStage:
    def __init__(self, *, resolver, cache, read_games, may_use, identity_guard=None, read_version_game=None):
        self.resolver = resolver
        self.cache = cache
        self.read_games = read_games
        self.read_version_game = read_version_game
        self.may_use = may_use
        self.identity_guard = identity_guard or nullcontext

    def _current(self, version_id):
        games = self.read_version_game(version_id) if self.read_version_game is not None else self.read_games()
        version = _versions(games).get(version_id)
        if version is None:
            raise ValueError("Acquired version is no longer in the active library")
        return games, version

    def _existing(self, version, history):
        if not history:
            return None
        prior = history[-1]
        matches = getattr(self.cache, "matches_assignment_identity", None)
        if not (matches(prior, version) if matches is not None else prior.version == version):
            raise ValueError("Existing artwork identity changed; manual review required")
        verifier = getattr(self.cache, "verify_assignment", None)
        if verifier is None or verifier(prior) is not True:
            raise ValueError("Existing artwork has not been verified")
        return {"status": "already_assigned", "image_sha256": prior.image_sha256,
                "revision": prior.revision}

    def __call__(self, job):
        games, version = self._current(job.version_id)
        existing = self._existing(version, self.cache.history(job.version_id))
        if existing:
            return existing
        # Exact source identity and region are optional verified profile fields,
        # never inferred from title similarity.
        query = CoverQuery(version.title, version.platform, version.edition,
                           job.request.get("artwork_region", ""),
                           job.request.get("artwork_source_id", ""))
        result = self.resolver.retrieve(query, allow_candidate=self.may_use, validate_image=_normalize)
        if result.status != "candidate" or not result.candidate or result.data is None:
            raise ValueError(f"Artwork {result.status}; retry or review required" + (" (" + "; ".join(result.issues) + ")" if result.issues else ""))
        if self.may_use(result.candidate) is not True:
            raise PermissionError("Automatic use of this artwork source is not permitted")
        with self.identity_guard():
            return self._assign_retrieved(job, version, result)

    def _assign_retrieved(self, job, version, result):
        current_games, current = self._current(job.version_id)
        if current != version:
            raise ValueError("Library version changed during artwork retrieval")
        label = f"{result.candidate.provider} {sha256(result.candidate.url.encode()).hexdigest()}"
        preview = self.cache.preview_assignment(current_games, job.version_id, result.data,
                                               source_label=label)
        if preview.prior is not None:
            return self._existing(version, [preview.prior])
        # Re-read immediately before committing; assign itself compares the
        # approved preview with the current cache contents in a transaction.
        latest_games, latest = self._current(job.version_id)
        if latest != version:
            raise ValueError("Library version changed before artwork assignment")
        assignment = self.cache.assign(latest_games, preview, confirmed=True,
                                       front_cover_confirmed=True, rights_confirmed=True)
        return {"status": "assigned", "provider": result.candidate.provider,
                "source_url": result.candidate.url, "image_sha256": assignment.image_sha256,
                "revision": assignment.revision}
