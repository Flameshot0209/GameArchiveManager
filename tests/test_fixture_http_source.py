"""Deterministic HTTP contract tests; no external network or archive files."""
from dataclasses import replace
from hashlib import sha256

import pytest

from game_archive_manager.library.fixture_http_source import (
    FixtureHttpSource, HttpRequest, HttpResponse, ScriptedHttpTransport,
    SourceChangedError, SourceInterruptedError, SourceProtocolError,
    MAX_SOURCE_BYTES, MAX_RANGE_BYTES, MAX_REQUESTS,
)

URL = "https://fixture.invalid/generated.bin"
TAG = '"fixture-v1"'
PAYLOAD = b"0123456789abcdefghi"
HEAD = HttpRequest("HEAD", URL, (("Accept-Encoding", "identity"),))
GET = HttpRequest("GET", URL, (("Accept-Encoding", "identity"), ("If-Match", TAG)))


def head(*, size=len(PAYLOAD), tag=TAG, advertised=True):
    headers = (("Content-Length", str(size)), ("ETag", tag))
    if advertised:
        headers += (("Accept-Ranges", "bytes"),)
    return HttpResponse(200, URL, headers)


def full(data=PAYLOAD):
    return HttpResponse(200, URL, (("Content-Length", str(len(data))), ("ETag", TAG)), (data,))


def interval(offset, count):
    end = offset + count - 1
    request = replace(GET, headers=GET.headers + (("Range", f"bytes={offset}-{end}"),))
    response = HttpResponse(206, URL, (("Content-Length", str(count)), ("ETag", TAG),
        ("Content-Range", f"bytes {offset}-{end}/{len(PAYLOAD)}")), (PAYLOAD[offset:end+1],))
    return request, response


def setup(*steps, metadata=None):
    transport = ScriptedHttpTransport(((HEAD, head() if metadata is None else metadata), *steps))
    source = FixtureHttpSource(transport, development_mode=True)
    return source, source.probe(URL), transport


def test_full_fetch_matches_exact_digest_and_request():
    source, identity, transport = setup((GET, full()))
    assert identity.size_bytes == len(PAYLOAD) and identity.etag == TAG
    assert identity.range_advertised
    assert source.fetch(identity, expected_sha256=sha256(PAYLOAD).hexdigest()) == PAYLOAD
    assert transport.requests == (HEAD, GET) and transport.remaining == 0


def test_ranges_reassemble_exact_bytes_with_last_short_chunk():
    steps = tuple(interval(i, min(5, len(PAYLOAD)-i)) for i in range(0, len(PAYLOAD), 5))
    source, identity, transport = setup(*steps)
    assert source.fetch(identity, use_ranges=True, chunk_size=5,
                        expected_sha256=sha256(PAYLOAD).hexdigest()) == PAYLOAD
    assert transport.requests == (HEAD, *(r for r, _ in steps))


def test_range_advertisement_is_not_required_or_proof():
    source, identity, _ = setup(interval(10, 9), metadata=head(advertised=False))
    assert not identity.range_advertised
    assert source.read_range(identity, 10, 9) == PAYLOAD[10:]


@pytest.mark.parametrize("url", ["https://example.org/a", "file:///tmp/a", "https://fixture.invalid/a/../b",
    "https://fixture.invalid/a?token=x", "https://user@fixture.invalid/a", "https://fixture.invalid/a#b",
    "https://fixture.invalid:443/a", "https://fixture.invalid//a", "https://fixture.invalid/a%2fb", None])
def test_only_reserved_canonical_fixture_paths(url):
    transport = ScriptedHttpTransport(())
    source = FixtureHttpSource(transport, development_mode=True)
    with pytest.raises(ValueError):
        source.probe(url)
    assert transport.requests == ()


@pytest.mark.parametrize("metadata", [head(size=0), head(size=MAX_SOURCE_BYTES+1), head(tag='W/"weak"'),
    head(tag="unquoted"), replace(head(), headers=(("ETag", TAG),)),
    replace(head(), headers=(("Content-Length", "unknown"), ("ETag", TAG))),
    replace(head(), headers=head().headers + (("content-length", "19"),)),
    replace(head(), headers=head().headers + (("Content-Encoding", "gzip"),)),
    replace(head(), headers=head().headers + (("Transfer-Encoding", "chunked"),)),
    replace(head(), headers=head().headers + (("X-Test", "bad\r\nvalue"),)),
    replace(head(), chunks=(b"x",)), replace(head(), status=302),
    replace(head(), url="https://fixture.invalid/other.bin")])
def test_invalid_head_never_issues_identity(metadata):
    transport = ScriptedHttpTransport(((HEAD, metadata),))
    source = FixtureHttpSource(transport, development_mode=True)
    with pytest.raises(SourceProtocolError):
        source.probe(URL)
    assert transport.requests == (HEAD,)


@pytest.mark.parametrize("status", [200, 301, 403, 404, 416, 429, 503])
def test_unexpected_range_status_never_returns_bytes(status):
    request, response = interval(5, 5)
    source, identity, transport = setup((request, replace(response, status=status)))
    with pytest.raises(SourceProtocolError):
        source.read_range(identity, 5, 5)
    assert transport.remaining == 0


@pytest.mark.parametrize("mode", ["etag", "precondition"])
def test_changed_representation_refused(mode):
    request, response = interval(5, 5)
    response = replace(response, status=412) if mode == "precondition" else replace(
        response, headers=tuple((k, '"fixture-v2"' if k == "ETag" else v) for k, v in response.headers))
    source, identity, _ = setup((request, response))
    with pytest.raises(SourceChangedError):
        source.read_range(identity, 5, 5)


@pytest.mark.parametrize("field,value", [("Content-Range", "bytes 0-4/19"),
    ("Content-Range", "bytes 5-9/20"), ("Content-Range", "bytes 5-9/*"),
    ("Content-Length", "4"), ("Content-Length", "6"), ("ETag", 'W/"fixture-v1"')])
def test_exact_range_metadata_required(field, value):
    request, response = interval(5, 5)
    response = replace(response, headers=tuple((k, value if k == field else v) for k, v in response.headers))
    source, identity, _ = setup((request, response))
    with pytest.raises(SourceProtocolError):
        source.read_range(identity, 5, 5)


@pytest.mark.parametrize("chunks,error", [((b"1234",), SourceInterruptedError),
    ((), SourceInterruptedError), ((b"123456",), SourceProtocolError),
    ((bytearray(b"12345"),), SourceProtocolError), ((b"", b"12345"), SourceProtocolError)])
def test_invalid_or_interrupted_body_not_returned(chunks, error):
    request, response = interval(5, 5)
    source, identity, _ = setup((request, replace(response, chunks=chunks)))
    with pytest.raises(error):
        source.read_range(identity, 5, 5)


def test_scripted_interruption_then_explicit_retry_of_same_interval():
    request, response = interval(5, 5)
    source, identity, transport = setup((request, SourceInterruptedError("fixture disconnected")), (request, response))
    with pytest.raises(SourceInterruptedError):
        source.read_range(identity, 5, 5)
    assert source.read_range(identity, 5, 5) == PAYLOAD[5:10]
    assert transport.requests == (HEAD, request, request)


def test_failed_multi_range_fetch_does_not_return_prefix():
    first = interval(0, 10)
    request, _ = interval(10, 9)
    source, identity, transport = setup(first, (request, SourceInterruptedError("fixture disconnected")))
    with pytest.raises(SourceInterruptedError):
        source.fetch(identity, use_ranges=True, chunk_size=10)
    assert transport.requests == (HEAD, first[0], request)


@pytest.mark.parametrize("offset,count", [(-1, 1), (True, 1), (0, True), (0, 0), (18, 2), (0, MAX_RANGE_BYTES+1)])
def test_invalid_range_refused_before_request(offset, count):
    source, identity, transport = setup()
    with pytest.raises(ValueError):
        source.read_range(identity, offset, count)
    assert transport.requests == (HEAD,)


def test_identity_must_be_current_and_issued_by_same_adapter():
    source, identity, transport = setup((HEAD, head()))
    other, foreign, _ = setup()
    with pytest.raises(ValueError):
        source.fetch(replace(identity))
    with pytest.raises(ValueError):
        source.fetch(foreign)
    fresh = source.probe(URL)
    assert fresh == identity and fresh is not identity
    with pytest.raises(ValueError):
        source.fetch(identity)
    assert transport.requests == (HEAD, HEAD)


def test_wrong_digest_fails_even_with_same_etag_and_length():
    source, identity, _ = setup((GET, full(b"x" + PAYLOAD[1:])))
    with pytest.raises(SourceProtocolError, match="SHA-256"):
        source.fetch(identity, expected_sha256=sha256(PAYLOAD).hexdigest())


def test_excessive_request_count_refused_before_fetch():
    source, identity, transport = setup(metadata=head(size=MAX_REQUESTS+1))
    with pytest.raises(ValueError, match="request count"):
        source.fetch(identity, use_ranges=True, chunk_size=1)
    assert transport.requests == (HEAD,)


def test_explicit_development_opt_in_and_transport_type():
    transport = ScriptedHttpTransport(())
    with pytest.raises(PermissionError):
        FixtureHttpSource(transport, development_mode=1)
    with pytest.raises(ValueError):
        FixtureHttpSource(object(), development_mode=True)
