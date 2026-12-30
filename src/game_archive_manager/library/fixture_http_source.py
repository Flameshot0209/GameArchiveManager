"""Scripted HTTP source contract for bounded synthetic download fixtures.

No sockets, URL fetching, redirects, credentials or filesystem writes. Only
reserved fixture.invalid URLs and an exact in-memory scripted transport are
accepted. Strong ETags identify a representation, not its authenticity.
"""
from collections import deque
from dataclasses import dataclass
from hashlib import sha256
import re
from urllib.parse import urlsplit

MAX_SOURCE_BYTES = 8 * 1024 * 1024
MAX_RANGE_BYTES = 1024 * 1024
MAX_REQUESTS = 128


class SourceProtocolError(ValueError):
    """Response cannot safely supply the requested representation bytes."""


class SourceChangedError(SourceProtocolError):
    """Remote representation identity no longer matches the reviewed source."""


class SourceInterruptedError(OSError):
    """Scripted transport interruption or incomplete response body."""


@dataclass(frozen=True)
class HttpRequest:
    method: str
    url: str
    headers: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class HttpResponse:
    status: int
    url: str
    headers: tuple[tuple[str, str], ...]
    chunks: tuple[bytes, ...] = ()


@dataclass(frozen=True)
class SourceIdentity:
    url: str
    size_bytes: int
    etag: str
    range_advertised: bool


class ScriptedHttpTransport:
    """Consume an exact sequence of fixture requests, never perform network IO."""

    def __init__(self, script):
        if type(script) is not tuple or len(script) > MAX_REQUESTS + 1:
            raise ValueError("Explicit bounded fixture request script required.")
        for step in script:
            if (type(step) is not tuple or len(step) != 2
                    or type(step[0]) is not HttpRequest
                    or type(step[1]) not in (HttpResponse, SourceInterruptedError)):
                raise ValueError("Exact scripted request and fixture response required.")
        self._script = deque(script)
        self._requests = []

    @property
    def requests(self):
        return tuple(self._requests)

    @property
    def remaining(self):
        return len(self._script)

    def request(self, request):
        if not self._script or self._script[0][0] != request:
            raise SourceProtocolError("Unexpected fixture HTTP request.")
        _, response = self._script.popleft()
        self._requests.append(request)
        if type(response) is SourceInterruptedError:
            raise response
        return response


def _fixture_url(url):
    if type(url) is not str or len(url) > 2048 or not url.isascii():
        raise ValueError("Exact synthetic HTTP fixture URL required.")
    if not re.fullmatch(r"https?://fixture\.invalid/[A-Za-z0-9._/-]+", url):
        raise ValueError("Only explicit fixture.invalid HTTP(S) paths are supported.")
    path = urlsplit(url).path
    if any(p in ("", ".", "..") for p in path[1:].split("/")):
        raise ValueError("Canonical synthetic fixture path required.")
    return url


def _headers(response):
    if type(response.headers) is not tuple or len(response.headers) > 64:
        raise SourceProtocolError("Explicit bounded response headers required.")
    result = {}
    for item in response.headers:
        if type(item) is not tuple or len(item) != 2:
            raise SourceProtocolError("Invalid response header pair.")
        key, value = item
        if (type(key) is not str or type(value) is not str or len(value) > 4096
                or not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key)
                or any(ord(c) < 32 or ord(c) > 126 for c in value)):
            raise SourceProtocolError("Invalid response header syntax.")
        key = key.lower()
        if key in result:
            raise SourceProtocolError("Ambiguous duplicate response header.")
        result[key] = value.strip()
    if result.get("content-encoding", "identity").lower() != "identity":
        raise SourceProtocolError("Encoded representation is unsupported.")
    if "transfer-encoding" in result:
        raise SourceProtocolError("Explicit identity Content-Length required.")
    return result


def _length(headers):
    raw = headers.get("content-length", "")
    if not re.fullmatch(r"[0-9]{1,10}", raw):
        raise SourceProtocolError("Known exact Content-Length required.")
    count = int(raw)
    if not 0 < count <= MAX_SOURCE_BYTES:
        raise SourceProtocolError("Response exceeds bounded fixture size or is empty.")
    return count


def _etag(headers):
    value = headers.get("etag", "")
    if not re.fullmatch(r'"[\x21\x23-\x7e]+"', value):
        raise SourceProtocolError("Strong quoted ETag required.")
    return value


def _body(response, expected):
    if type(response.chunks) is not tuple or len(response.chunks) > MAX_REQUESTS:
        raise SourceProtocolError("Explicit bounded response body chunks required.")
    data = bytearray()
    for chunk in response.chunks:
        if type(chunk) is not bytes or not chunk:
            raise SourceProtocolError("Immutable nonempty response chunks required.")
        if len(chunk) > expected - len(data):
            raise SourceProtocolError("Response contains excess bytes.")
        data.extend(chunk)
    if len(data) != expected:
        raise SourceInterruptedError("Incomplete response body; no bytes accepted.")
    return bytes(data)


class FixtureHttpSource:
    """Probe and fetch only the exact representation approved by this instance."""

    def __init__(self, transport, *, development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit development-only HTTP fixture opt-in required.")
        if type(transport) is not ScriptedHttpTransport:
            raise ValueError("Exact scripted HTTP transport required; live IO disabled.")
        self._transport = transport
        self._issued = None

    def _response(self, request, status):
        response = self._transport.request(request)
        if response.url != request.url:
            raise SourceProtocolError("Redirected or changed response URL refused.")
        if type(response.status) is not int:
            raise SourceProtocolError("Exact HTTP status required.")
        if response.status == 412:
            raise SourceChangedError("Representation precondition failed.")
        if response.status != status:
            raise SourceProtocolError(f"Expected HTTP {status}; received {response.status}.")
        return response, _headers(response)

    def probe(self, url):
        self._issued = None
        url = _fixture_url(url)
        request = HttpRequest("HEAD", url, (("Accept-Encoding", "identity"),))
        response, headers = self._response(request, 200)
        if response.chunks != () or "content-range" in headers:
            raise SourceProtocolError("Unexpected HEAD response body or partial metadata.")
        size = _length(headers)
        tag = _etag(headers)
        identity = SourceIdentity(url, size, tag, headers.get("accept-ranges", "").lower() == "bytes")
        self._issued = identity
        return identity

    def _require(self, identity):
        if type(identity) is not SourceIdentity or identity is not self._issued:
            raise ValueError("Exact current probed source identity required.")

    def _get(self, identity, offset=None, count=None):
        self._require(identity)
        headers = (("Accept-Encoding", "identity"), ("If-Match", identity.etag))
        if offset is not None:
            end = offset + count - 1
            headers += (("Range", f"bytes={offset}-{end}"),)
        request = HttpRequest("GET", identity.url, headers)
        response, fields = self._response(request, 200 if offset is None else 206)
        if _etag(fields) != identity.etag:
            raise SourceChangedError("Representation ETag changed.")
        expected = identity.size_bytes if offset is None else count
        if _length(fields) != expected:
            raise SourceProtocolError("Response length does not match request.")
        if offset is None:
            if "content-range" in fields:
                raise SourceProtocolError("Unexpected range in full response.")
        elif fields.get("content-range") != f"bytes {offset}-{end}/{identity.size_bytes}":
            raise SourceProtocolError("Content-Range does not match exact requested interval.")
        return _body(response, expected)

    def read_range(self, identity, offset, count):
        self._require(identity)
        if (type(offset) is not int or type(count) is not int or offset < 0
                or not 0 < count <= MAX_RANGE_BYTES or offset + count > identity.size_bytes):
            raise ValueError("Exact bounded byte interval required.")
        # Accept-Ranges is a hint only; the actual 206 response is authoritative.
        return self._get(identity, offset, count)

    def fetch(self, identity, *, use_ranges=False, chunk_size=MAX_RANGE_BYTES, expected_sha256=None):
        self._require(identity)
        if type(use_ranges) is not bool or type(chunk_size) is not int or not 0 < chunk_size <= MAX_RANGE_BYTES:
            raise ValueError("Explicit bounded fixture fetch mode required.")
        if expected_sha256 is not None and (type(expected_sha256) is not str
                or not re.fullmatch(r"[0-9a-f]{64}", expected_sha256)):
            raise ValueError("Exact lowercase SHA-256 expected digest required.")
        if use_ranges:
            if (identity.size_bytes + chunk_size - 1) // chunk_size > MAX_REQUESTS:
                raise ValueError("Fixture fetch exceeds bounded request count.")
            data = b"".join(self.read_range(identity, offset, min(chunk_size, identity.size_bytes-offset))
                            for offset in range(0, identity.size_bytes, chunk_size))
        else:
            data = self._get(identity)
        if expected_sha256 is not None and sha256(data).hexdigest() != expected_sha256:
            raise SourceProtocolError("Fetched bytes do not match expected SHA-256.")
        return data
