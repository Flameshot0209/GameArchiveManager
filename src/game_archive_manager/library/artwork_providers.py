"""Account-independent artwork candidates, with explicit source authority.

No fuzzy or first-result selection. Index-based adapters require permitted
metadata supplied by the caller; a provider never implies permission to
retrieve or redistribute every image at a matching URL.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from html.parser import HTMLParser
from pathlib import PurePosixPath
import re
import io
import json
from urllib.error import HTTPError
import zipfile
import xml.etree.ElementTree as ET
import unicodedata
from urllib.parse import quote, unquote, urlsplit

LIBRETRO_ROOT = "https://thumbnails.libretro.com"
LIBRETRO_SYSTEMS = {
    "PS1": "Sony - PlayStation", "PS2": "Sony - PlayStation 2",
    "PS3": "Sony - PlayStation 3", "PSP": "Sony - PlayStation Portable",
    "GBA": "Nintendo - Game Boy Advance", "DS": "Nintendo - Nintendo DS",
    "3DS": "Nintendo - Nintendo 3DS", "Wii": "Nintendo - Wii",
    "GameCube": "Nintendo - GameCube", "Xbox": "Microsoft - Xbox",
    "Switch": "Nintendo - Nintendo Switch",
}
_REGIONS = {"USA", "Europe", "Japan", "World", "Australia", "Korea", "France",
            "Germany", "Italy", "Spain", "Canada", "United Kingdom"}
_REGION_ORDER = {"USA": "US", "Europe": "EN", "Japan": "JA", "World": "EN"}


def _normalized(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def _https_host(url, host):
    parts = urlsplit(url)
    return (parts.scheme == "https" and parts.netloc == host and not parts.fragment
            and not parts.username and not parts.password)


@dataclass(frozen=True)
class CoverQuery:
    title: str
    platform: str
    edition: str = ""
    region: str = ""
    source_id: str = ""


@dataclass(frozen=True)
class CoverCandidate:
    provider: str
    title: str
    platform: str
    edition: str
    region: str
    url: str
    source_id: str = ""


class AmbiguousCover(ValueError):
    pass


def _catalog_title_key(title):
    """Conservative catalog spelling equivalence; never drop release qualifiers."""
    # No-Intro often moves the article before a subtitle to the end of the title.
    title=re.sub(r"^(.+?),\s*(The|A|An)(?=\s*(?:[-:]|$))",
                 lambda m:m[2]+" "+m[1],title,flags=re.IGNORECASE)
    title=unicodedata.normalize("NFKD",title).casefold()
    title="".join(c for c in title if not unicodedata.combining(c))
    title=title.replace("&"," and ").replace("'", "").replace("\u2019","")
    return " ".join("".join(c if c.isalnum() else " " for c in title).split())


def _platform_qualified_title(query):
    """Only remove an explicit annotation of the already selected platform."""
    from .console_aliases import canonical_console
    if query.edition or query.source_id:
        return None
    found = re.fullmatch(r"(.+) \(([^()]+) version\)", query.title, re.IGNORECASE)
    if not found:
        return None
    platform = canonical_console(query.platform)
    return found[1] if platform and canonical_console(found[2]) == platform else None


def _libretro_ampersand_key(title):
    # The public thumbnail catalog uses an underscore in filenames containing
    # ampersands. Restrict this fallback to that provider and that exact
    # substitution; never normalize away edition, release, or platform words.
    return _catalog_title_key(title.replace("&", "_")) if "&" in title else ""


def _region_rank(candidate, preferred_regions):
    regions=tuple(_normalized(part) for part in candidate.region.split(","))
    for index,region in enumerate(preferred_regions):
        if _normalized(region) in regions:
            return (index,len(regions)!=1)
    return None


class _CoverIndex:
    """Index candidate identity once; exact_cover remains the final authority."""
    def __init__(self, candidates):
        self.rows = tuple(candidates)
        self.libretro_sanitized = {}
        self.exact = {}
        self.spelling = {}
        for i, item in enumerate(self.rows):
            prefix = (_normalized(item.platform), _normalized(item.edition))
            self.exact.setdefault((*prefix, _normalized(item.title)), []).append(i)
            key = _catalog_title_key(item.title)
            if key:
                self.spelling.setdefault((*prefix, key), []).append(i)
                if item.provider == "Libretro" and "_" in item.title:
                    self.libretro_sanitized.setdefault((*prefix, key), []).append(i)

    def matching(self, query, catalog_spelling):
        prefix = (_normalized(query.platform), _normalized(query.edition))
        titles = (query.title,)
        alternate = _platform_qualified_title(query) if catalog_spelling else None
        if alternate:
            titles += (alternate,)
        indices = set()
        for title in titles:
            indices.update(self.exact.get((*prefix, _normalized(title)), ()))
            if catalog_spelling:
                indices.update(self.spelling.get((*prefix, _catalog_title_key(title)), ()))
                sanitized = _libretro_ampersand_key(title)
                if sanitized:
                    indices.update(self.libretro_sanitized.get((*prefix, sanitized), ()))
        # Preserve original order, including duplicate URLs and region variants.
        return tuple(self.rows[i] for i in sorted(indices))


def exact_cover(query, candidates, *, preferred_regions=(), catalog_spelling=False):
    candidates = tuple(candidates)
    candidate = _exact_cover(query, candidates, preferred_regions=preferred_regions,
                             catalog_spelling=catalog_spelling)
    if candidate is not None or not catalog_spelling:
        return candidate
    alternate = _platform_qualified_title(query)
    if alternate:
        return _exact_cover(replace(query, title=alternate), candidates,
                            preferred_regions=preferred_regions, catalog_spelling=True)
    return None


def _exact_cover(query, candidates, *, preferred_regions=(), catalog_spelling=False):
    seen, equivalent = {}, {}
    platform, edition, title = map(_normalized, (query.platform, query.edition, query.title))
    catalog_key = _catalog_title_key(query.title) if catalog_spelling else ""
    region_key = _normalized(query.region)
    sanitized = _libretro_ampersand_key(query.title) if catalog_spelling else ""
    for item in candidates:
        if (_normalized(item.platform) != platform
                or _normalized(item.edition) != edition):
            continue
        if query.region and _normalized(item.region) != region_key:
            regions = [part.strip() for part in item.region.split(",")]
            if (not all(region in _REGIONS for region in regions)
                    or region_key not in {_normalized(region) for region in regions}):
                continue
        if query.source_id and item.source_id != query.source_id:
            continue
        if _normalized(item.title)==title:
            seen[item.url]=item
        elif (catalog_key and _catalog_title_key(item.title) == catalog_key
              or sanitized and item.provider == "Libretro" and "_" in item.title
              and _catalog_title_key(item.title) == sanitized):
            equivalent[item.url]=item
    if not seen and equivalent:
        # A spelling fallback cannot silently collapse distinct catalog titles.
        if len({_normalized(item.title) for item in equivalent.values()})!=1:
            raise AmbiguousCover("Multiple equivalent catalog titles; exact identity required")
        seen=equivalent
    if len(seen)>1 and not query.region and not query.source_id and preferred_regions:
        ranked=[(_region_rank(item,preferred_regions),item) for item in seen.values()]
        ranked=[(rank,item) for rank,item in ranked if rank is not None]
        if ranked:
            best=min(rank for rank,_ in ranked)
            seen={item.url:item for rank,item in ranked if rank==best}
    if len(seen) > 1:
        raise AmbiguousCover("Multiple exact artwork candidates; region or source ID required")
    return next(iter(seen.values()), None)


class _Links(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            value = dict(attrs).get("href")
            if value:
                self.links.append(value)


_LANGUAGES = {"En", "Ja", "Fr", "De", "Es", "It", "Nl", "Pt", "Sv", "No",
              "Da", "Fi", "Ko", "Zh", "Ru", "Pl", "Cs", "Hu", "Tr"}


def _libretro_title(stem):
    # No-Intro commonly groups regions and language variants. Only recognized
    # region/language syntax is separated; demo, revision, edition, virtual
    # console and other qualifiers remain part of the distinct release title.
    title = stem
    language_suffix = re.fullmatch(r"(.+) \(([^()]+)\)", title)
    if language_suffix and all(part.strip() in _LANGUAGES for part in language_suffix[2].split(",")):
        title = language_suffix[1]
    found = re.fullmatch(r"(.+) \(([^()]+)\)", title)
    if found:
        regions = [part.strip() for part in found[2].split(",")]
        if all(region in _REGIONS for region in regions):
            return found[1], ", ".join(regions)
    return stem, ""


class LibretroProvider:
    name = "Libretro"

    def __init__(self, fetch):
        self.fetch = fetch
        self._indexes = {}
        self._matching_indexes = {}

    def matching_candidates(self, query, catalog_spelling):
        system = LIBRETRO_SYSTEMS.get(query.platform)
        if not system or query.source_id or query.edition:
            return ()
        if system not in self._matching_indexes:
            self._matching_indexes[system] = _CoverIndex(self.candidates(query))
        return self._matching_indexes[system].matching(query, catalog_spelling)

    def _tree(self, url):
        data = json.loads(self.fetch(url, max_bytes=16 * 1024 * 1024))
        if (type(data) is not dict or data.get("truncated") is not False
                or type(data.get("tree")) is not list
                or len(data["tree"]) > 100000):
            raise ValueError("Incomplete or invalid public Libretro repository index")
        return data["tree"]

    def _github_index(self, system, platform):
        # The public project repositories are the upstream thumbnail source.
        # Two bounded tree requests per system (no credentials, no per-game
        # search calls). No query parameters or untrusted URL following.
        repository = system.replace(" ", "_")
        api = f"https://api.github.com/repos/libretro-thumbnails/{repository}/git/trees/"
        root = self._tree(api + "master")
        folders = [item for item in root if type(item) is dict
                   and item.get("path") == "Named_Boxarts" and item.get("type") == "tree"]
        if len(folders) != 1:
            return ()
        revision = folders[0].get("sha")
        if not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{40}", revision):
            raise ValueError("Invalid Libretro repository tree reference")
        raw = f"https://raw.githubusercontent.com/libretro-thumbnails/{repository}/master/Named_Boxarts/"
        rows = []
        for item in self._tree(api + revision):
            if type(item) is not dict or item.get("type") != "blob":
                continue
            name = item.get("path")
            if (not isinstance(name, str) or "/" in name or "\x00" in name
                    or "\\" in name or not name.endswith(".png")
                    or name in (".png", "..png") or type(item.get("size")) is not int
                    or not 0 < item["size"] <= 8 * 1024 * 1024):
                continue
            title, region = _libretro_title(PurePosixPath(name).stem)
            rows.append(CoverCandidate(self.name, title, platform, "", region,
                                       raw + quote(name, safe="")))
        return tuple(rows)

    def upstream_candidate(self, candidate):
        """Exact upstream counterpart for an indexed CDN asset that returned 404.

        Never substitute a different release, region or filename; the resolver
        separately checks permission for the raw upstream URL before fetching.
        """
        system = LIBRETRO_SYSTEMS.get(candidate.platform)
        if not system or candidate.provider != self.name:
            return None
        base = f"{LIBRETRO_ROOT}/{quote(system, safe='')}/Named_Boxarts/"
        if not candidate.url.startswith(base):
            return None
        name = unquote(candidate.url[len(base):])
        if (not name.endswith(".png") or name in (".png","..png")
                or any(c in name for c in ('/', '\\', '%', '\x00'))
                or candidate.url != base + quote(name, safe="")):
            return None
        repository = system.replace(" ", "_")
        raw = f"https://raw.githubusercontent.com/libretro-thumbnails/{repository}/master/Named_Boxarts/"
        return replace(candidate, url=raw + quote(name, safe=""))

    def candidates(self, query):
        system = LIBRETRO_SYSTEMS.get(query.platform)
        if not system or query.source_id or query.edition:
            return ()
        base = f"{LIBRETRO_ROOT}/{quote(system, safe='')}/Named_Boxarts/"
        if system not in self._indexes:
            try:
                page = self.fetch(base, max_bytes=16 * 1024 * 1024)
            except HTTPError as exc:
                if exc.code != 404:
                    raise
                page = b""
            parser = _Links()
            parser.feed(page.decode("utf-8"))
            rows = []
            for href in parser.links:
                parts = urlsplit(href)
                name = unquote(parts.path)
                if (parts.scheme or parts.netloc or parts.query or parts.fragment
                        or "/" in name or "\\" in name or not name.endswith(".png")
                        or name in (".png", "..png")):
                    continue
                title, region = _libretro_title(PurePosixPath(name).stem)
                rows.append(CoverCandidate(self.name, title, query.platform, "", region,
                                           base + quote(name, safe="")))
            self._indexes[system] = tuple(rows) or self._github_index(system, query.platform)
        return self._indexes[system]


@dataclass(frozen=True)
class GameTDBEntry:
    game_id: str
    title: str
    platform: str
    region: str
    edition: str = ""


class GameTDBProvider:
    """An explicit permitted GameTDB metadata index, never guessed game IDs."""
    name = "GameTDB"

    def __init__(self, entries):
        self.entries = tuple(entries)
        self._matching_indexes = {}

    def matching_candidates(self, query, catalog_spelling):
        if query.platform not in ("Wii", "GameCube"):
            return ()
        if query.platform not in self._matching_indexes:
            self._matching_indexes[query.platform] = _CoverIndex(self.candidates(query))
        return self._matching_indexes[query.platform].matching(query, catalog_spelling)

    @classmethod
    def from_database_zip(cls, data, *, max_zip_bytes=32 * 1024 * 1024,
                          max_xml_bytes=128 * 1024 * 1024):
        """Read the official account-free Wii/GameCube metadata format.

        The supplied database bytes must come from an authorized distribution.
        No game file is opened or extracted; unknown types/regions are skipped.
        """
        if not isinstance(data, bytes) or not 0 < len(data) <= max_zip_bytes:
            raise ValueError("GameTDB database ZIP exceeds configured bounds")
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = [item for item in archive.infolist() if item.filename == "wiitdb.xml"]
            if len(members) != 1 or not 0 < members[0].file_size <= max_xml_bytes:
                raise ValueError("Expected one bounded wiitdb.xml metadata member")
            with archive.open(members[0]) as source:
                xml = source.read(max_xml_bytes + 1)
            if len(xml) > max_xml_bytes or len(xml) != members[0].file_size:
                raise ValueError("GameTDB metadata size mismatch")
        # Reject declarations and non-UTF8 input before parsing untrusted XML.
        decoded = xml.decode("utf-8-sig")
        if "<!DOCTYPE" in decoded.upper() or "<!ENTITY" in decoded.upper() or "\x00" in decoded:
            raise ValueError("XML entity declarations and NULs are not supported")
        region_map = {"NTSC-U": "USA", "PAL": "Europe", "NTSC-J": "Japan",
                      "NTSC-K": "Korea"}
        types = {"": "Wii", "Wii": "Wii", "GameCube": "GameCube"}
        result = []
        for _event, element in ET.iterparse(io.StringIO(decoded), events=("end",)):
            if element.tag != "game":
                continue
            code = (element.findtext("id") or "").strip()
            # The official database encodes ordinary Wii discs with
            # an explicit empty type; other types denote distinct content.
            raw_type = element.findtext("type")
            platform = types.get(raw_type.strip()) if raw_type is not None else None
            region = region_map.get((element.findtext("region") or "").strip())
            # The exact language-specific title is preferable to decorated
            # index labels. Only recognized metadata is used.
            language = "JA" if region == "Japan" else "EN"
            title = element.findtext(f"./locale[@lang='{language}']/title") or element.get("name", "")
            title = title.strip()
            if platform and region and title and re.fullmatch(r"[A-Z0-9]{6}", code):
                result.append(GameTDBEntry(code, title, platform, region))
            element.clear()
        return cls(result)

    def candidates(self, query):
        if query.platform not in ("Wii", "GameCube"):
            return ()
        result = []
        for entry in self.entries:
            country = _REGION_ORDER.get(entry.region)
            if (entry.platform != query.platform or not country
                    or not re.fullmatch(r"[A-Z0-9]{6}", entry.game_id)):
                continue
            url = f"https://art.gametdb.com/wii/cover/{country}/{entry.game_id}.png"
            result.append(CoverCandidate(self.name, entry.title, entry.platform,
                                         entry.edition, entry.region, url, entry.game_id))
        return tuple(result)


class OnlineGameTDBProvider:
    """Fetch the documented account-free Wii/GC index lazily in the artwork worker."""
    name = "GameTDB"
    DATABASE_URL = "https://www.gametdb.com/wiitdb.zip"

    def __init__(self, fetch):
        self.fetch = fetch
        self._provider = None

    def candidates(self, query):
        if query.platform not in ("Wii", "GameCube"):
            return ()
        if self._provider is None:
            data = self.fetch(self.DATABASE_URL, max_bytes=32 * 1024 * 1024)
            self._provider = GameTDBProvider.from_database_zip(data)
        return self._provider.candidates(query)


    def matching_candidates(self, query, catalog_spelling):
        if query.platform not in ("Wii", "GameCube"):
            return ()
        if self._provider is None:
            self.candidates(query)  # lazy authorized metadata loading
        return self._provider.matching_candidates(query, catalog_spelling)


class LaunchBoxProvider:
    """Opt-in adapter for permitted metadata/URLs; no assumed public API."""
    name = "LaunchBox"

    def __init__(self, entries=(), *, automated_access_verified=False):
        self.entries = tuple(entries)
        self.enabled = automated_access_verified is True

    def candidates(self, query):
        if not self.enabled:
            return ()
        return tuple(item for item in self.entries if item.provider == self.name
                     and _https_host(item.url, "images.launchbox-app.com"))


@dataclass(frozen=True)
class CoverResult:
    status: str
    candidate: CoverCandidate | None
    data: bytes | None
    issues: tuple[str, ...]


class ArtworkResolver:
    """Provider order is configurable; rights, access and image decoding external."""
    def __init__(self, providers, fetch, *, maximum_image_bytes=8 * 1024 * 1024,
                 preferred_regions=(), catalog_spelling=False):
        self.providers = tuple(providers)
        self.fetch = fetch
        self.maximum_image_bytes = maximum_image_bytes
        self.preferred_regions=tuple(preferred_regions)
        if any(region not in _REGIONS for region in self.preferred_regions):
            raise ValueError("Unknown cover region preference")
        self.catalog_spelling=catalog_spelling is True

    def retrieve(self, query, *, allow_candidate=None, validate_image=None):
        from .artwork_transport import ArtworkDeferred
        issues = []
        deferred = []
        for provider in self.providers:
            phase = "catalog"
            try:
                matching = getattr(provider, "matching_candidates", None)
                candidates = (matching(query, self.catalog_spelling) if callable(matching)
                              else provider.candidates(query))
                candidate = exact_cover(query, candidates,
                                        preferred_regions=self.preferred_regions,catalog_spelling=self.catalog_spelling)
                if candidate is None:
                    issues.append(provider.name + ": no matching release")
                    continue
                if allow_candidate is not None and allow_candidate(candidate) is not True:
                    issues.append(provider.name + ": use not permitted")
                    continue
                phase = "cover download"
                try:
                    data = self.fetch(candidate.url, max_bytes=self.maximum_image_bytes)
                except HTTPError as exc:
                    # The published directory can list files the CDN no longer
                    # serves. Only a 404 permits the exact independently scoped
                    # upstream counterpart; never bypass denial/rate limits.
                    if exc.code != 404 or not isinstance(provider, LibretroProvider):
                        raise
                    upstream = provider.upstream_candidate(candidate)
                    if upstream is None or (allow_candidate is not None
                                            and allow_candidate(upstream) is not True):
                        raise
                    exc.close()
                    data = self.fetch(upstream.url, max_bytes=self.maximum_image_bytes)
                    candidate = upstream
                phase = "image validation"
                if not data or len(data) > self.maximum_image_bytes:
                    raise ValueError("Artwork response exceeds configured bounds")
                if validate_image is not None:
                    validate_image(data)
                return CoverResult("candidate", candidate, data, tuple(issues))
            except AmbiguousCover:
                # Do not silently choose a different provider when identity is ambiguous.
                return CoverResult("review", None, None, tuple(issues + [provider.name + ": ambiguous"]))
            except ArtworkDeferred as exc:
                deferred.append(exc.seconds)
                issues.append(f"{provider.name}: temporarily unavailable")
            except HTTPError as exc:
                issues.append(f"{provider.name}: {phase} HTTP {exc.code}")
                exc.close()
            except (OSError, ValueError) as exc:
                issues.append(f"{provider.name}: {phase} {type(exc).__name__}")
        if deferred:
            raise ArtworkDeferred(min(deferred))
        return CoverResult("unavailable", None, None, tuple(issues))
