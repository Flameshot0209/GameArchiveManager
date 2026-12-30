"""Vimm's Lair public listing discovery, strictly separate from retrieval.

The public metadata host currently permits crawling in robots.txt; actual
download origins disallow it. A listing is NOT permission, proof of an archive,
or an AuthorizedRelease. No transfer endpoints, form submissions, redirects,
credentials, or download URLs are used by this adapter.
"""
from dataclasses import dataclass
from html.parser import HTMLParser
import re
from time import monotonic, sleep
from urllib.robotparser import RobotFileParser

from .archive_matching import _format_key
from .title_identity import logical_title
from .authorized_transport import AuthorizedHTTPS

BASE = "https://vimm.net"
ROBOTS = BASE + "/robots.txt"
PLATFORMS = {name: name for name in ("PS1", "PS2", "PS3", "PSP", "GBA", "DS",
                                    "3DS", "GameCube", "Wii", "Xbox", "Xbox360",
                                    "NES", "SNES", "N64", "GB", "GBC", "Genesis",
                                    "Dreamcast", "Saturn", "WiiU")}
SECTIONS = tuple("ABCDEFGHIJKLMNOPQRSTUVWXYZ") + ("#",)
_LINK = re.compile(r"/vault/([0-9]{1,10})\Z")
_ARTICLE = re.compile(r"^(.+),\s*(the|a|an)$", re.I)


def listing_url(platform, section):
    if platform not in PLATFORMS or section not in SECTIONS:
        raise ValueError("No public Vimm listing for this console or section")
    system = PLATFORMS[platform]
    if section == "#":
        return f"{BASE}/vault/?p=list&system={system}&section=number"
    return f"{BASE}/vault/{system}/{section}"


class _MetadataScope:
    def __init__(self, platform):
        self.urls = frozenset([ROBOTS, *(listing_url(platform, s) for s in SECTIONS)])

    def permits(self, url):
        return url in self.urls


@dataclass(frozen=True)
class Listing:
    source_id: str
    title: str
    region: str
    revision: str
    size: str = ""  # Published display value only; never invent exact bytes.


@dataclass(frozen=True)
class DiscoveryMatch:
    version_id: str
    title: str
    candidates: tuple[Listing, ...]
    status: str


class _ListingParser(HTMLParser):
    """Read title/region/version columns from the public listing table."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.headers = []
        self.header_seen = False
        self.cells = None
        self.cell = None
        self.link = None
        self.rows = []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "tr":
            self.cells = []
            self.cell = self.link = None
        elif self.cells is not None and tag in ("td", "th"):
            self.cell = {"text": [], "titles": [], "links": [], "header": tag == "th"}
        elif self.cell is not None and tag == "a":
            m = _LINK.fullmatch(a.get("href") or "")
            self.link = [m[1], []] if m else None
        elif self.cell is not None and tag == "img" and a.get("class") == "flag":
            if a.get("title"):
                self.cell["titles"].append(a["title"])

    def handle_data(self, value):
        if self.cell is not None:
            self.cell["text"].append(value)
        if self.link is not None:
            self.link[1].append(value)

    def handle_endtag(self, tag):
        if tag == "a" and self.link is not None and self.cell is not None:
            self.cell["links"].append((self.link[0], " ".join("".join(self.link[1]).split())))
            self.link = None
        elif tag in ("td", "th") and self.cell is not None and self.cells is not None:
            self.cells.append(self.cell)
            self.cell = self.link = None
        elif tag == "tr" and self.cells is not None:
            cells = self.cells
            self.cells = self.cell = self.link = None
            if not cells:
                return
            text = [" ".join("".join(cell["text"]).split()) for cell in cells]
            if all(cell["header"] for cell in cells):
                headers = [name.casefold() for name in text]
                if headers[:3] == ["title", "region", "version"]:
                    self.headers = headers
                    self.header_seen = True
                else:
                    self.headers = []
                return
            if not self.headers or len(cells) != len(self.headers) or len(cells[0]["links"]) != 1:
                return
            source, title = cells[0]["links"][0]
            region = ", ".join(cells[1]["titles"]) or text[1]
            size_index = next((i for i, name in enumerate(self.headers) if name in ("size", "file size")), None)
            size = text[size_index] if size_index is not None else ""
            if not title or any(len(value) > 240 or any(ord(c) < 32 for c in value)
                                for value in (title, region, text[2], size)):
                raise ValueError("Invalid public listing metadata")
            self.rows.append(Listing(source, title, region, text[2], size))
            if len(self.rows) > 10000:
                raise ValueError("Public listing exceeds the bounded row count")


def parse_listing(data):
    parser = _ListingParser()
    parser.feed(data.decode("utf-8", "strict"))
    parser.close()
    if not parser.header_seen:
        raise ValueError("Public listing format changed or access was denied; no matches inferred")
    return tuple(dict.fromkeys(parser.rows))


def _key(title, platform):
    title = logical_title(title, platform)
    match = _ARTICLE.fullmatch(title)
    if match:
        title = match[2] + " " + match[1]
    return _format_key(title)


def _sections(names, platform):
    result = set()
    for name in names:
        key = _key(name, platform)
        if not key:
            continue
        options = [key]
        words = key.split()
        if len(words) > 1 and words[0] in ("the", "a", "an"):
            options.append(" ".join(words[1:]))
        for value in options:
            initial = value[0].upper()
            result.add(initial if initial in SECTIONS[:-1] else "#")
    return result


def discover(platform, versions, aliases, *, fetch=None, cancelled=lambda: False,
             progress=lambda message: None, clock=monotonic, wait=sleep):
    """One explicitly requested console; only relevant alphabet sections.

    Results remain advisory even for a single normalized match; editions,
    region variants and shared IDs never become executable acquisition jobs.
    """
    if platform not in PLATFORMS:
        raise ValueError("Vimm's public listing does not cover this console")
    versions = tuple(versions)
    if any(v.platform != platform for v in versions):
        raise ValueError("Discovery is scoped to exactly one console")
    if fetch is None:
        fetch = AuthorizedHTTPS((_MetadataScope(platform),), timeout=12).fetch
    scope = _MetadataScope(platform)
    next_request = 0.0
    interval = 1.5

    def read(url, maximum):
        nonlocal next_request
        if not scope.permits(url):
            raise PermissionError("Not a permitted public metadata route")
        if cancelled():
            raise InterruptedError("Stopped before the next metadata request")
        if next_request > clock():
            wait(next_request-clock())
        if cancelled():
            raise InterruptedError("Stopped before the next metadata request")
        next_request = clock() + interval
        return fetch(url, max_bytes=maximum)

    raw = read(ROBOTS, 64 * 1024).decode("utf-8", "strict")
    if not re.search(r"(?im)^user-agent\s*:", raw) or not re.search(r"(?im)^(?:disallow|allow)\s*:", raw):
        raise PermissionError("Could not verify public metadata crawl permission")
    robots = RobotFileParser()
    robots.parse(raw.splitlines())
    delay = robots.crawl_delay("GameArchiveManager") or robots.crawl_delay("*")
    rate = robots.request_rate("GameArchiveManager") or robots.request_rate("*")
    if delay:
        interval = max(interval, delay)
    if rate and rate.requests > 0:
        interval = max(interval, rate.seconds / rate.requests)
    # Do not sleep indefinitely or ignore a stricter source policy.
    if interval > 30:
        raise PermissionError("Public metadata crawl interval requires an external review")
    next_request = max(next_request, clock() + interval)
    names = {v.version_id: (v.title, *(a.title for a in aliases if a.game_id == v.game_id
                                     and a.platform in ("", platform))) for v in versions}
    sections = sorted(set().union(*(_sections(v, platform) for v in names.values())))
    index = {}
    for i, section in enumerate(sections, 1):
        url = listing_url(platform, section)
        if not robots.can_fetch("GameArchiveManager", url):
            raise PermissionError("Public metadata route is disallowed by robots.txt")
        progress(f"Reading public listing {i}/{len(sections)} ({section})")
        for listing in parse_listing(read(url, 4 * 1024 * 1024)):
            index.setdefault(_key(listing.title, platform), set()).add(listing)
    result = []
    for v in versions:
        found = set().union(*(index.get(_key(name, platform), set()) for name in names[v.version_id]))
        candidates = tuple(sorted(found, key=lambda row: (row.title.casefold(), row.region, row.revision, row.source_id)))
        status = ("No matching listing" if not candidates else
                  "Multiple listings - review" if len(candidates) > 1 else "Listing found - review")
        if candidates and v.edition:
            status = "Edition needs review"
        result.append(DiscoveryMatch(v.version_id, v.title, candidates, status))
    return tuple(result)
