"""Development-only selection over caller-supplied authorized source metadata.

No source discovery, network, filesystem, download capability or library write.
A unique ranked candidate is advisory; its metadata is not proof of contents.
"""
from dataclasses import dataclass
import re

from .archive_matching import MatchCatalog, _exact, _id, _text
from .title_identity import logical_title

MAX_CANDIDATES = 512
_EXT = re.compile(r"\.[a-z0-9]{1,12}\Z")


def _token(value, label, *, blank=False):
    _text(value, label, blank=blank)
    if (len(value) > 240 or any(ord(c) < 32 for c in value)
            or (blank and value != "" and not value.strip())):
        raise ValueError(f"Invalid {label}.")
    return _exact(value)


def _tokens(values, label, *, allow_empty=False):
    if type(values) is not tuple or (not values and not allow_empty):
        raise ValueError(f"Explicit immutable {label} required.")
    keys = tuple(_token(v, label) for v in values)
    if len(set(keys)) != len(keys):
        raise ValueError(f"Duplicate {label}.")
    return keys


def _formats(values):
    if type(values) is not tuple or not values:
        raise ValueError("Explicit output format combination required.")
    if any(type(v) is not str or not _EXT.fullmatch(v) for v in values):
        raise ValueError("Invalid canonical output extension.")
    return tuple(sorted(values))


@dataclass(frozen=True)
class SourcePolicy:
    source_id: str
    platform: str
    language_priority: tuple[str, ...]
    region_priority: tuple[str, ...]
    archive_formats: tuple[str, ...]
    output_combinations: tuple[tuple[str, ...], ...]

    def __post_init__(self):
        _id(self.source_id)
        _token(self.platform, "platform")
        _tokens(self.language_priority, "language priority")
        _tokens(self.region_priority, "region priority")
        if len(set(_formats(self.archive_formats))) != len(self.archive_formats):
            raise ValueError("Explicit unique archive extensions required.")
        if type(self.output_combinations) is not tuple or not self.output_combinations:
            raise ValueError("Explicit output combinations required.")
        if len(set(_formats(v) for v in self.output_combinations)) != len(self.output_combinations):
            raise ValueError("Duplicate output combinations.")


@dataclass(frozen=True)
class SourceRequest:
    version_id: str
    revision: str = ""
    disc: str = ""

    def __post_init__(self):
        _id(self.version_id)
        _token(self.revision, "revision", blank=True)
        _token(self.disc, "disc", blank=True)


@dataclass(frozen=True)
class SourceCandidate:
    candidate_id: str
    source_id: str
    platform: str
    title: str
    edition: str | None
    revision: str | None
    disc: str | None
    languages: tuple[str, ...]
    region: str | None
    archive_format: str | None
    output_formats: tuple[str, ...] = ()

    def __post_init__(self):
        _id(self.candidate_id)
        _id(self.source_id)
        _token(self.platform, "platform")
        _token(self.title, "title")
        for key in ("edition", "revision", "disc"):
            value = getattr(self, key)
            if value is not None:
                _token(value, key, blank=True)
        _tokens(self.languages, "language metadata", allow_empty=True)
        if self.region is not None:
            _token(self.region, "region")
        if self.archive_format is not None:
            _formats((self.archive_format,))
        if type(self.output_formats) is not tuple:
            raise ValueError("Immutable output formats required.")
        if self.output_formats:
            _formats(self.output_formats)


@dataclass(frozen=True)
class CandidateDecision:
    candidate: SourceCandidate
    status: str
    rank: tuple[int, int] | None = None
    matched_version_ids: tuple[str, ...] = ()
    matched_package_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class SourceSelection:
    request: SourceRequest
    policy: SourcePolicy
    status: str
    decisions: tuple[CandidateDecision, ...]
    recommended: SourceCandidate | None


def _title_keys(title, platform):
    return {_exact(title), _exact(logical_title(title, platform))}


def _identity(catalog, candidate):
    platform = _exact(candidate.platform)
    keys = _title_keys(candidate.title, candidate.platform)
    versions = []
    for row in catalog.versions:
        if _exact(row.platform) != platform:
            continue
        names = _title_keys(row.title, row.platform)
        for alias in catalog.aliases:
            if alias.game_id == row.game_id and (
                    not alias.platform or _exact(alias.platform) == platform):
                names.update(_title_keys(alias.title, row.platform))
        if keys.intersection(names) and (candidate.edition is None
                             or _exact(row.edition) == _exact(candidate.edition)):
            versions.append(row.version_id)
    packages = [p.package_id for p in catalog.packages
                if _exact(p.platform) == platform and keys.intersection(_title_keys(p.title, p.platform))]
    return tuple(sorted(versions)), tuple(sorted(packages))


def review_source_candidates(catalog, pending_version_ids, request, policy, candidates,
                             *, development_mode=False):
    """Filter by exact console/identity, language, region and declared formats.

    Pending IDs are an explicit caller snapshot, not inferred from missing files.
    No fuzzy title/edition fallback, implicit region priority or tie breaking.
    All evidence and exclusions remain available, including ambiguous ownership.
    """
    if development_mode is not True:
        raise PermissionError("Explicit development-only source review required.")
    if (type(catalog) is not MatchCatalog or type(request) is not SourceRequest
            or type(policy) is not SourcePolicy):
        raise ValueError("Exact catalog, request and source policy required.")
    if type(pending_version_ids) is not tuple:
        raise ValueError("Explicit immutable pending version IDs required.")
    for vid in pending_version_ids:
        _id(vid)
    by_id = {row.version_id: row for row in catalog.versions}
    if (len(set(pending_version_ids)) != len(pending_version_ids)
            or any(v not in by_id for v in pending_version_ids)
            or request.version_id not in pending_version_ids):
        raise ValueError("Request must belong to the exact pending version snapshot.")
    target = by_id[request.version_id]
    if _exact(target.platform) != _exact(policy.platform):
        raise ValueError("Source policy console does not match the requested version.")
    if (type(candidates) is not tuple or len(candidates) > MAX_CANDIDATES
            or any(type(c) is not SourceCandidate for c in candidates)
            or len({c.candidate_id for c in candidates}) != len(candidates)):
        raise ValueError("Unique bounded immutable candidate records required.")
    languages = _tokens(policy.language_priority, "language priority")
    regions = _tokens(policy.region_priority, "region priority")
    outputs = {_formats(v) for v in policy.output_combinations}
    decisions = []
    for candidate in candidates:
        if candidate.source_id != policy.source_id:
            decisions.append(CandidateDecision(candidate, "wrong_source"))
            continue
        if _exact(candidate.platform) != _exact(policy.platform):
            decisions.append(CandidateDecision(candidate, "wrong_console"))
            continue
        versions, packages = _identity(catalog, candidate)
        rank = None
        if target.version_id not in versions:
            status = "different_identity"
        elif len(versions) != 1 or packages:
            status = "ambiguous_identity"
        elif any(v is None for v in (candidate.edition, candidate.revision, candidate.disc)):
            status = "unknown_release"
        elif (_exact(candidate.revision) != _exact(request.revision)
              or _exact(candidate.disc) != _exact(request.disc)):
            status = "different_release"
        elif not candidate.languages:
            status = "unknown_language"
        elif not (language_matches := [i for i, lang in enumerate(languages)
                                        if lang in _tokens(candidate.languages, "language metadata")]):
            status = "language_excluded"
        elif candidate.region is None:
            status = "unknown_region"
        elif _exact(candidate.region) not in regions:
            status = "region_excluded"
        elif candidate.archive_format is None or not candidate.output_formats:
            status = "unknown_format"
        elif (candidate.archive_format not in policy.archive_formats
              or _formats(candidate.output_formats) not in outputs):
            status = "format_excluded"
        else:
            status = "eligible"
            rank = (min(language_matches), regions.index(_exact(candidate.region)))
        decisions.append(CandidateDecision(candidate, status, rank, versions, packages))
    eligible = [d for d in decisions if d.rank is not None]
    if not eligible:
        return SourceSelection(request, policy, "no_eligible_candidate", tuple(decisions), None)
    best_rank = min(d.rank for d in eligible)
    best = [d for d in eligible if d.rank == best_rank]
    if len(best) != 1:
        return SourceSelection(request, policy, "ambiguous_best_rank", tuple(decisions), None)
    # An eligible candidate does not authorize acquisition: a fresh review of
    # metadata, rights, storage, and actual content remains required.
    return SourceSelection(request, policy, "unique_candidate", tuple(decisions), best[0].candidate)
