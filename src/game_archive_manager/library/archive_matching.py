"""Review-only filename matching over explicit library and inventory snapshots.

Names are evidence, not game identities. Never open an archive, alter a library,
infer a console from an extension, choose a preferred version, or write a link.
Package suggestions retain package IDs and member version IDs separately.
"""
from __future__ import annotations

from dataclasses import dataclass
from collections import defaultdict
import re
import unicodedata

from .archive_inventory import ArchiveInventory, InventoryScope
from .archive_path_evidence import LocatedArchiveEvidence, _canonical_path
from .drive_identity import ArchiveLocation
from .title_identity import logical_title

_REGION = re.compile(r"\s*\((USA|Europe|Japan|World|Australia|Canada|Korea|China|Asia)\)$", re.I)


def _text(value, label, blank=False):
    if (not isinstance(value, str) or "\x00" in value
            or (not blank and not value.strip())):
        raise ValueError(f"Invalid {label}.")
    return value


def _id(value):
    _text(value, "stable ID")
    if value != value.strip():
        raise ValueError("Stable IDs must not have surrounding whitespace.")
    return value


def _exact(text):
    return " ".join(unicodedata.normalize("NFC", text).casefold().split())


def _format_key(text):
    # Keep every letter/digit, including Roman numerals and edition tokens.
    # Punctuation and accents may collide: all matching IDs remain visible.
    value = unicodedata.normalize("NFD", _exact(text))
    value = "".join(c for c in value if not unicodedata.combining(c))
    return " ".join("".join(c if c.isalnum() else " " for c in value).split())


@dataclass(frozen=True)
class VersionName:
    game_id: str
    version_id: str
    title: str
    platform: str
    edition: str = ""

    def __post_init__(self):
        _id(self.game_id)
        _id(self.version_id)
        _text(self.title, "game title")
        _text(self.platform, "platform")
        _text(self.edition, "edition", blank=True)


@dataclass(frozen=True)
class ScopedAlias:
    game_id: str
    title: str
    platform: str = ""

    def __post_init__(self):
        _id(self.game_id)
        _text(self.title, "alias")
        _text(self.platform, "alias platform", blank=True)


@dataclass(frozen=True)
class PackageName:
    package_id: str
    title: str
    platform: str
    member_version_ids: tuple[str, ...]

    def __post_init__(self):
        _id(self.package_id)
        _text(self.title, "package title")
        _text(self.platform, "platform")
        if not isinstance(self.member_version_ids, tuple) or not self.member_version_ids:
            raise ValueError("Explicit package membership is required.")
        for vid in self.member_version_ids:
            _id(vid)
        if len(set(self.member_version_ids)) != len(self.member_version_ids):
            raise ValueError("Duplicate package member version.")


@dataclass(frozen=True)
class MatchCatalog:
    versions: tuple[VersionName, ...]
    aliases: tuple[ScopedAlias, ...] = ()
    packages: tuple[PackageName, ...] = ()

    def __post_init__(self):
        for rows, cls in ((self.versions, VersionName), (self.aliases, ScopedAlias),
                          (self.packages, PackageName)):
            if not isinstance(rows, tuple) or any(type(row) is not cls for row in rows):
                raise ValueError("Explicit immutable catalog records required.")
        versions = {row.version_id: row for row in self.versions}
        if len(versions) != len(self.versions):
            raise ValueError("Duplicate version ID.")
        titles = {}
        for row in self.versions:
            if titles.setdefault(row.game_id, row.title) != row.title:
                raise ValueError("Conflicting title for the same game ID.")
        for alias in self.aliases:
            if alias.game_id not in titles:
                raise ValueError("Alias owner is absent from catalog.")
        if len({p.package_id for p in self.packages}) != len(self.packages):
            raise ValueError("Duplicate package ID.")
        for package in self.packages:
            if any(vid not in versions or _exact(versions[vid].platform) != _exact(package.platform)
                   for vid in package.member_version_ids):
                raise ValueError("Package membership is missing or cross-platform.")


@dataclass(frozen=True)
class MatchTarget:
    kind: str
    target_id: str
    title: str
    platform: str
    game_id: str | None = None
    edition: str = ""
    member_version_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class NameEvidence:
    source: str
    compared_name: str
    comparison: str
    region_removed: str | None
    edition_unspecified: bool


@dataclass(frozen=True)
class MatchSuggestion:
    target: MatchTarget
    evidence: tuple[NameEvidence, ...]


@dataclass(frozen=True)
class ArchiveMatch:
    archive: LocatedArchiveEvidence
    filename: str
    status: str  # exact / normalized / ambiguous / unmatched
    suggestions: tuple[MatchSuggestion, ...]

    @property
    def requires_review(self):
        return True


@dataclass(frozen=True)
class ArchiveMatchReport:
    scope: InventoryScope
    platform: str
    matches: tuple[ArchiveMatch, ...]


def _validate_inventory(inventory):
    if type(inventory) is not ArchiveInventory or not inventory.reviewable:
        raise ValueError("Complete reviewable inventory required.")
    if type(inventory.scope) is not InventoryScope or not isinstance(inventory.candidates, tuple):
        raise ValueError("Invalid inventory scope or candidates.")
    paths = set()
    for row in inventory.candidates:
        if type(row) is not LocatedArchiveEvidence or type(row.location) is not ArchiveLocation:
            raise ValueError("Invalid located archive evidence.")
        path = _canonical_path(row.observed_path)
        if (path != row.observed_path or not path.startswith(inventory.scope.directory + "\\")
                or row.location != ArchiveLocation(inventory.scope.volume_id, path[3:])
                or path in paths):
            raise ValueError("Candidate path is inconsistent, duplicated or outside scope.")
        _text(row.file_id, "file ID")
        _text(row.modified_token, "modification token")
        if type(row.size_bytes) is not int or row.size_bytes < 0:
            raise ValueError("Invalid candidate size.")
        name = path.rsplit("\\", 1)[-1]
        stem, dot, extension = name.rpartition(".")
        if not dot or not stem or "." + extension.lower() not in inventory.scope.extensions:
            raise ValueError("Candidate filename does not match inventory extensions.")
        paths.add(path)


def match_archive_inventory(inventory: ArchiveInventory, catalog: MatchCatalog, *,
                            platform: str) -> ArchiveMatchReport:
    """Match only the caller's explicit platform, never infer from file format.

    Exact and formatting-equivalent matches are unioned, not ranked away.
    A single final recognized region tag is also considered as a weaker name
    variant, with the original tag retained as evidence. No generic removal
    of parentheses, revision, disc number, sequel, remake, or edition text.
    Even a unique exact match is only a suggestion.
    """
    _validate_inventory(inventory)
    if type(catalog) is not MatchCatalog:
        raise ValueError("Explicit match catalog required.")
    platform = _text(platform, "explicit platform")
    key = _exact(platform)
    exact_index = defaultdict(list)
    formatted_index = defaultdict(list)
    aliases = defaultdict(list)
    for alias in catalog.aliases:
        if not alias.platform or _exact(alias.platform) == key:
            aliases[alias.game_id].append(alias)

    def add(target, name, source, unspecified=False):
        exact = _exact(name)
        formatted = _format_key(name)
        if exact:
            record = (target, name, source, unspecified)
            exact_index[exact].append(record)
            if formatted:
                formatted_index[formatted].append(record)

    for row in catalog.versions:
        if _exact(row.platform) != key:
            continue
        target = MatchTarget("version", row.version_id, row.title, row.platform,
                             row.game_id, row.edition)
        names = [(row.title, "canonical")]
        logical = logical_title(row.title, row.platform)
        if logical != row.title:
            names.append((logical, "trusted console qualifier"))
        for alias in aliases[row.game_id]:
            names.append((alias.title, "scoped alias" if alias.platform else "global alias"))
            logical_alias = logical_title(alias.title, row.platform)
            if logical_alias != alias.title:
                names.append((logical_alias, "alias console qualifier"))
        for name, source in names:
            add(target, name, source, bool(row.edition.strip()))
            if row.edition.strip():
                add(target, name + " (" + row.edition + ")", source + " + edition")
                add(target, name + " - " + row.edition, source + " + edition")

    for row in catalog.packages:
        if _exact(row.platform) == key:
            target = MatchTarget("package", row.package_id, row.title, row.platform,
                                 member_version_ids=row.member_version_ids)
            add(target, row.title, "package name")

    matches = []
    for archive in sorted(inventory.candidates, key=lambda row: row.observed_path):
        filename = archive.observed_path.rsplit("\\", 1)[-1]
        stem = filename.rsplit(".", 1)[0]
        variants = [(stem, None)]
        region = _REGION.search(stem)
        if region and stem[:region.start()].strip():
            variants.append((stem[:region.start()].rstrip(), region.group(1)))
        hits = defaultdict(set)
        for name, removed in variants:
            for index, lookup, mode in ((exact_index, _exact(name), "exact"),
                                         (formatted_index, _format_key(name), "formatting")):
                for target, compared, source, unspecified in index.get(lookup, ()):
                    # Avoid redundant weaker evidence for the same exact name.
                    if mode == "formatting" and _exact(name) == _exact(compared):
                        continue
                    hits[target].add(NameEvidence(source, compared, mode, removed, unspecified))
        suggestions = tuple(MatchSuggestion(target, tuple(sorted(evidence, key=lambda e:
            (e.region_removed or "", e.comparison, e.source, e.compared_name, e.edition_unspecified))))
            for target, evidence in sorted(hits.items(), key=lambda pair: (pair[0].kind, pair[0].target_id)))
        if not suggestions:
            status = "unmatched"
        elif len(suggestions) > 1:
            status = "ambiguous"
        elif any(e.comparison == "exact" and e.region_removed is None and not e.edition_unspecified
                 for e in suggestions[0].evidence):
            status = "exact"
        else:
            status = "normalized"
        matches.append(ArchiveMatch(archive, filename, status, suggestions))
    return ArchiveMatchReport(inventory.scope, platform, tuple(matches))
