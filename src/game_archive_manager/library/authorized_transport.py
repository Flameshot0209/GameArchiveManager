"""Bounded HTTPS transport for explicitly permitted automated sources.

No credentials, scraping, CAPTCHA bypass, or implicit mirror discovery.
A profile must document automated access to the exact host and paths.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from urllib.error import HTTPError
from urllib.parse import urlsplit, unquote
from urllib.request import build_opener, HTTPRedirectHandler, Request


@dataclass(frozen=True)
class AccessRule:
    host: str
    path_prefix: str
    permission_reference: str

    def permits(self, url):
        parts = urlsplit(url)
        path = unquote(parts.path)
        # Reject encoded traversal, alternate separators, credentials, queries
        # and ports. Source-specific authenticated profiles are out of scope.
        return (bool(self.permission_reference.strip())
                and parts.scheme == "https" and parts.netloc == self.host
                and self.path_prefix.startswith("/")
                and (path.startswith(self.path_prefix) if self.path_prefix.endswith("/")
                     else path == self.path_prefix)
                and "\\" not in path and "%" not in path
                and not any(segment in (".", "..") for segment in path.split("/"))
                and not any(ord(char) < 32 for char in url + path)
                and not parts.query and not parts.fragment)


def require_archive_source(url, rules):
    """Enforce documented transfer authorization, not metadata crawl access."""
    hostname = (urlsplit(url).hostname or "").rstrip(".").casefold()
    # Public Vimm metadata is separately scoped. The observed download origins
    # disallow automated crawling, and no permitted transfer contract was verified.
    # Do not allow a user-supplied catalog string to override this restriction.
    if hostname == "vimm.net" or hostname.endswith(".vimm.net"):
        raise PermissionError("Vimm automated file transfers are not authorized; use public listing discovery or a separately permitted source")
    if not any(rule.permits(url) for rule in rules):
        raise PermissionError("Release URL lacks explicit automated access permission or rule")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise HTTPError(req.full_url, code, "Redirect requires an independently permitted source",
                        headers, fp)


class ResumeUnavailable(ValueError):
    """The authorized origin did not honor a conditional range."""


def strong_etag(value):
    return isinstance(value, str) and bool(re.fullmatch(r'"[\x21\x23-\x7e]{0,512}"', value))


class AuthorizedHTTPS:
    def __init__(self, rules, *, timeout=30, opener=None):
        self.rules = tuple(rules)
        if timeout <= 0:
            raise ValueError("A positive network timeout is required")
        self.timeout = timeout
        self.opener = opener if opener is not None else build_opener(_NoRedirect())

    def open(self, url, *, max_bytes):
        if max_bytes <= 0 or not any(rule.permits(url) for rule in self.rules):
            raise ValueError("URL is not covered by an explicit automated access rule")
        request = Request(url, headers={"User-Agent": "GameArchiveManager/1.0",
                                        "Accept-Encoding": "identity"})
        response = self.opener.open(request, timeout=self.timeout)
        try:
            if response.geturl() != url:
                raise ValueError("Unexpected redirected response")
            if getattr(response, "status", 200) != 200 or response.headers.get("Content-Range"):
                raise ValueError("Unexpected partial response to full request")
            size = response.headers.get("Content-Length")
            if size is not None and not 0 < int(size) <= max_bytes:
                raise ValueError("Response exceeds authorized byte bound")
            if response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise ValueError("Unexpected response encoding")
            return _BoundedResponse(response, max_bytes, int(size) if size is not None else None,
                                    response.headers.get("ETag"))
        except BaseException:
            response.close()
            raise

    def probe_size(self, url, *, max_bytes):
        """Read only authorized origin metadata. Unknown size remains unknown."""
        if type(max_bytes) is not int or max_bytes <= 0 or not any(rule.permits(url) for rule in self.rules):
            raise ValueError("URL is not covered by an explicit automated access rule")
        request = Request(url, method="HEAD", headers={"User-Agent": "GameArchiveManager/1.0",
                                                       "Accept-Encoding": "identity"})
        try:
            response = self.opener.open(request, timeout=self.timeout)
        except HTTPError as exc:
            if exc.code in (405, 501):
                exc.close()
                return None
            exc.close()
            raise
        try:
            if (response.geturl() != url or response.status != 200
                    or response.headers.get("Content-Range")
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"):
                raise ValueError("Unexpected size metadata response")
            sizes = response.headers.get_all("Content-Length", [])
            if not sizes:
                return None
            if len(sizes) != 1 or not re.fullmatch(r"[0-9]{1,16}", sizes[0]):
                raise ValueError("Invalid or ambiguous Content-Length")
            size = int(sizes[0])
            if not 0 < size <= max_bytes:
                raise ValueError("Source size exceeds authorized byte bound or is empty")
            return size
        finally:
            response.close()

    def open_range(self, url, *, max_bytes, offset, total, etag):
        if (not all(type(x) is int for x in (offset, total, max_bytes))
                or not 0 < offset < total <= max_bytes or not strong_etag(etag)
                or not any(rule.permits(url) for rule in self.rules)):
            raise ValueError("Invalid authorized conditional range")
        request = Request(url, headers={"User-Agent": "GameArchiveManager/1.0",
                                        "Accept-Encoding": "identity",
                                        "Range": f"bytes={offset}-", "If-Range": etag})
        try:
            response = self.opener.open(request, timeout=self.timeout)
        except HTTPError as exc:
            if exc.code in (412, 416):
                exc.close()
                raise ResumeUnavailable("Origin rejected the saved representation") from exc
            raise
        try:
            if response.geturl() != url:
                raise ValueError("Unexpected redirected response")
            if response.status == 200:
                raise ResumeUnavailable("Origin did not honor the conditional range")
            remaining = total-offset
            if (response.status != 206
                    or response.headers.get("Content-Range") != f"bytes {offset}-{total-1}/{total}"
                    or response.headers.get("Content-Length") != str(remaining)
                    or response.headers.get("ETag") != etag
                    or response.headers.get("Content-Encoding", "identity").lower() != "identity"):
                raise ValueError("Conditional range response differs from saved representation")
            return _BoundedResponse(response, remaining, remaining, etag)
        except BaseException:
            response.close()
            raise

    def fetch(self, url, *, max_bytes):
        with self.open(url, max_bytes=max_bytes) as response:
            chunks = []
            while block := response.read(1024 * 1024):
                chunks.append(block)
            return b"".join(chunks)


class _BoundedResponse:
    def __init__(self, response, maximum, length=None, etag=None):
        self.response = response
        self.remaining = maximum
        self.length = length
        self.etag = etag if strong_etag(etag) else None

    def read(self, size=-1):
        if size == 0:
            return b""
        limit = self.remaining + 1 if size < 0 else min(size, self.remaining + 1)
        block = self.response.read(limit)
        self.remaining -= len(block)
        if self.remaining < 0:
            raise ValueError("Response exceeded authorized byte bound")
        return block

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.response.close()
