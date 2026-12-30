"""Offline console-first source adapter contract and complete fixture search.

The adapter accepts only immutable caller-supplied metadata, no URLs, file
paths, credentials, transport or production authority. Search is complete for
the supplied fixture catalog only; a result does not establish availability,
ownership, authorization, or actual archive contents.
"""
from dataclasses import dataclass

from .archive_matching import _exact, _id
from .pending_download_review import PendingSnapshot, review_pending_sources
from .source_selection import (
    MAX_CANDIDATES, SourceCandidate, SourcePolicy, SourceRequest, SourceSelection,
    _title_keys, _token,
)

MAX_SOURCE_ROWS = 4096
MAX_QUERY_TITLES = 64


def _dev(value):
    if value is not True:
        raise PermissionError("Explicit development-only source adapter required.")


@dataclass(frozen=True)
class SourceQuery:
    source_id: str
    platform: str
    request: SourceRequest
    title_keys: tuple[str, ...]


@dataclass(frozen=True)
class FixtureSourceCatalog:
    source_id: str
    revision: int
    candidates: tuple[SourceCandidate, ...]

    def __post_init__(self):
        _id(self.source_id)
        if type(self.revision) is not int or self.revision < 0:
            raise ValueError("Explicit nonnegative fixture source revision required.")
        if (type(self.candidates) is not tuple or len(self.candidates) > MAX_SOURCE_ROWS
                or any(type(c) is not SourceCandidate for c in self.candidates)):
            raise ValueError("Bounded immutable source catalog required.")
        if (any(c.source_id != self.source_id for c in self.candidates)
                or len({c.candidate_id for c in self.candidates}) != len(self.candidates)):
            raise ValueError("Source catalog contains foreign or duplicate candidate IDs.")


@dataclass(frozen=True)
class SourceSearchResult:
    query: SourceQuery
    source_revision: int
    candidates: tuple[SourceCandidate, ...]
    console_rows_examined: int


@dataclass(frozen=True)
class SourceSearchReview:
    snapshot: PendingSnapshot
    result: SourceSearchResult
    selection: SourceSelection


def build_source_query(snapshot, request, policy, *, development_mode=False):
    """Bind the search to an exact pending version, source and console."""
    _dev(development_mode)
    if (type(snapshot) is not PendingSnapshot or type(request) is not SourceRequest
            or type(policy) is not SourcePolicy):
        raise ValueError("Exact pending snapshot, request and policy required.")
    if _exact(snapshot.platform) != _exact(policy.platform):
        raise ValueError("Source policy console differs from the snapshot.")
    targets = [row.version for row in snapshot.rows
               if row.status == "pending" and row.version.version_id == request.version_id]
    if len(targets) != 1:
        raise ValueError("Exact pending version required before source search.")
    target = targets[0]
    if (target not in snapshot.library.catalog.versions
            or _exact(target.platform) != _exact(policy.platform)):
        raise ValueError("Pending identity differs from the catalog or console.")
    keys = _title_keys(target.title, target.platform)
    for alias in snapshot.library.catalog.aliases:
        if alias.game_id == target.game_id and (
                not alias.platform or _exact(alias.platform) == _exact(target.platform)):
            keys.update(_title_keys(alias.title, target.platform))
    keys.discard("")
    if not keys or len(keys) > MAX_QUERY_TITLES:
        raise ValueError("Source query title count outside bounds; review aliases.")
    for key in keys:
        _token(key, "query title")
    return SourceQuery(policy.source_id, _exact(policy.platform), request, tuple(sorted(keys)))


def search_fixture_catalog(catalog, query, *, development_mode=False):
    """Search the exact source and console first, then the trusted title keys.

    Retain all matching release variants for the selection engine to evaluate.
    Never truncate an over-limit search to an apparently unique best result.
    """
    _dev(development_mode)
    if type(catalog) is not FixtureSourceCatalog or type(query) is not SourceQuery:
        raise ValueError("Exact fixture catalog and source query required.")
    if catalog.source_id != query.source_id:
        raise ValueError("Source catalog does not match the query.")
    if (type(query.request) is not SourceRequest
            or _token(query.platform, "query console") != query.platform
            or type(query.title_keys) is not tuple
            or not 0 < len(query.title_keys) <= MAX_QUERY_TITLES
            or tuple(sorted(set(query.title_keys))) != query.title_keys
            or any(_token(key, "query title") != key for key in query.title_keys)):
        raise ValueError("Invalid canonical source query.")
    keys = set(query.title_keys)
    matches, count = [], 0
    for candidate in catalog.candidates:
        if _exact(candidate.platform) != query.platform:
            continue
        count += 1
        if keys.intersection(_title_keys(candidate.title, candidate.platform)):
            matches.append(candidate)
            if len(matches) > MAX_CANDIDATES:
                raise ValueError("Source search exceeds candidate bounds; no partial selection.")
    return SourceSearchResult(query, catalog.revision,
                              tuple(sorted(matches, key=lambda c: c.candidate_id)), count)


def review_fixture_source(snapshot, request, policy, catalog, *, development_mode=False):
    """Compose pending-library review, complete fixture search and ranking."""
    _dev(development_mode)
    query = build_source_query(snapshot, request, policy, development_mode=True)
    result = search_fixture_catalog(catalog, query, development_mode=True)
    selection = review_pending_sources(snapshot, request, policy, result.candidates,
                                       development_mode=True)
    return SourceSearchReview(snapshot, result, selection)


def revalidate_fixture_source(reviewed, snapshot, catalog, *, development_mode=False):
    """Require unchanged search and library evidence before further planning.

    This returns advisory evidence only, never a dispatch token. A caller
    must supply a newly read snapshot; no database or source is locked here.
    """
    _dev(development_mode)
    if type(reviewed) is not SourceSearchReview:
        raise ValueError("Exact source search review required.")
    fresh = review_fixture_source(snapshot, reviewed.selection.request,
                                  reviewed.selection.policy, catalog,
                                  development_mode=True)
    if fresh != reviewed:
        raise ValueError("Source search or pending library evidence changed; review again.")
    return fresh
