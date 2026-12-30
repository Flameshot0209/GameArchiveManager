"""Independent HTTP range-reader contracts, exact simulated responses only."""
from dataclasses import replace
from uuid import uuid4

import pytest

from game_archive_manager.library.http_fixture_range_reader import (
    FixtureHttpRangeReader, require_source, read_chunk,
)
from game_archive_manager.library.fixture_http_source import (
    SourceInterruptedError, SourceProtocolError,
)
from test_fixture_http_source import setup, interval, head, PAYLOAD, HEAD, URL


def reader(*steps, reference=PAYLOAD, metadata=None):
    adapter, identity, transport = setup(*steps, metadata=metadata)
    return FixtureHttpRangeReader(adapter, identity, reference, development_mode=True), transport


def test_exact_ranges_and_suffix_reads():
    first, last = interval(0, 5), interval(15, 4)
    bound, transport = reader(first, last)
    assert read_chunk(PAYLOAD, bound.source_id, bound, 0, 5) == PAYLOAD[:5]
    assert read_chunk(PAYLOAD, bound.source_id, bound, 15, 5) == PAYLOAD[15:]
    assert transport.requests == (HEAD, first[0], last[0])


def test_reprobed_identity_stable_without_range_hint():
    old, _ = reader()
    fresh, _ = reader(metadata=head(advertised=False))
    assert old.source_id == fresh.source_id
    require_source(PAYLOAD, old.source_id, fresh)


@pytest.mark.parametrize("change", ["tag", "reference", "size"])
def test_representation_change_refuses_old_binding(change):
    old, _ = reader()
    if change == "tag":
        fresh, transport = reader(metadata=head(tag='"v2"'))
    elif change == "reference":
        fresh, transport = reader(reference=b"x" + PAYLOAD[1:])
    else:
        fresh, transport = reader(reference=PAYLOAD[:-1], metadata=head(size=len(PAYLOAD)-1))
    assert fresh.source_id != old.source_id
    with pytest.raises(ValueError, match="binding"):
        require_source(PAYLOAD, old.source_id, fresh)
    assert transport.requests == (HEAD,)


def test_no_local_fallback_for_remote_binding():
    bound, transport = reader()
    with pytest.raises(ValueError, match="matching range reader"):
        read_chunk(PAYLOAD, bound.source_id, None, 0, 5)
    with pytest.raises(ValueError, match="HTTP-bound"):
        require_source(PAYLOAD, str(uuid4()), bound)
    assert transport.requests == (HEAD,)


def test_local_generated_byte_mode_preserved():
    local_id = str(uuid4())
    assert read_chunk(PAYLOAD, local_id, None, 15, 5) == PAYLOAD[15:]


def test_incorrect_bytes_with_matching_etag_are_rejected():
    request, response = interval(5, 5)
    bound, _ = reader((request, replace(response, chunks=(b"xxxxx",))))
    with pytest.raises(SourceProtocolError, match="independent synthetic reference"):
        read_chunk(PAYLOAD, bound.source_id, bound, 5, 5)


def test_interruption_cannot_substitute_reference_bytes():
    request, response = interval(5, 5)
    bound, transport = reader((request, SourceInterruptedError("fixture disconnect")), (request, response))
    with pytest.raises(SourceInterruptedError):
        read_chunk(PAYLOAD, bound.source_id, bound, 5, 5)
    assert read_chunk(PAYLOAD, bound.source_id, bound, 5, 5) == PAYLOAD[5:10]
    assert transport.requests == (HEAD, request, request)


def test_reprobe_invalidates_reader_until_new_binding_is_created():
    adapter, identity, transport = setup((HEAD, head()))
    bound = FixtureHttpRangeReader(adapter, identity, PAYLOAD, development_mode=True)
    fresh = adapter.probe(URL)
    with pytest.raises(ValueError, match="probed source identity"):
        bound.read(0, 5)
    assert FixtureHttpRangeReader(adapter, fresh, PAYLOAD, development_mode=True).source_id == bound.source_id
    assert transport.requests == (HEAD, HEAD)


@pytest.mark.parametrize("offset,count", [(True, 5), (0, True), (-1, 1), (19, 1), (0, 0)])
def test_invalid_interval_rejected_without_get(offset, count):
    bound, transport = reader()
    with pytest.raises(ValueError, match="bounded transfer interval"):
        read_chunk(PAYLOAD, bound.source_id, bound, offset, count)
    assert transport.requests == (HEAD,)


def test_explicit_fixture_authorization_and_reference_size():
    adapter, identity, transport = setup()
    with pytest.raises(PermissionError):
        FixtureHttpRangeReader(adapter, identity, PAYLOAD, development_mode=1)
    with pytest.raises(ValueError, match="source size"):
        FixtureHttpRangeReader(adapter, identity, PAYLOAD[:-1], development_mode=True)
    assert transport.requests == (HEAD,)
