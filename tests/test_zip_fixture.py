"""In-memory generated archives only; never open an archive path."""
from compression import zstd
from hashlib import sha256
from io import BytesIO
import bz2
import lzma
import stat
import struct
import zlib
import warnings
import zipfile

import pytest

from game_archive_manager.library import zip_fixture as module
from game_archive_manager.library.zip_fixture import review_zip_fixture


def archive(entries, compression=zipfile.ZIP_STORED):
    output = BytesIO()
    with zipfile.ZipFile(output, "w", compression=compression) as book:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", UserWarning)
            for name, data in entries:
                book.writestr(name, data)
    return output.getvalue()


def review(payload):
    return review_zip_fixture(payload, development_mode=True)


@pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA, zipfile.ZIP_ZSTANDARD])
def test_valid_members_and_exact_digests(compression):
    payload = archive([("Game 1.bin", b"abc"), ("empty.txt", b"")], compression)
    result = review(payload)
    assert result.archive_sha256 == sha256(payload).hexdigest()
    assert result.archive_bytes == len(payload) and result.expanded_bytes == 3
    assert [(m.name, m.byte_count, m.sha256, m.data) for m in result.members] == [
        ("Game 1.bin", 3, sha256(b"abc").hexdigest(), b"abc"),
        ("empty.txt", 0, sha256(b"").hexdigest(), b"")]


@pytest.mark.parametrize("name", ["../escape", "/absolute", "C:drive", "a/b", "a\\b",
    "CON", "nul.txt", "COM1.bin", "LPT9 .txt", "trailing.", "trailing ", ".hidden",
    "a:stream", "a?b", "a\t", "é.bin", "x" * 121])
def test_unsafe_names(name):
    with pytest.raises(ValueError, match="name"):
        review(archive([(name, b"x")]))


@pytest.mark.parametrize("names", [("same.bin", "same.bin"), ("A.bin", "a.BIN")])
def test_name_collisions(names):
    with pytest.raises(ValueError, match="collision"):
        review(archive([(name, b"x") for name in names]))


@pytest.mark.parametrize("mode", [stat.S_IFLNK, stat.S_IFIFO, stat.S_IFDIR])
def test_special_members(mode):
    info = zipfile.ZipInfo("member.bin")
    info.create_system = 3
    info.external_attr = (mode | 0o777) << 16
    with pytest.raises(ValueError, match="type"):
        review(archive([(info, b"x")]))


def test_non_supported_compression():
    payload = bytearray(archive([("a", b"a")]))
    central = struct.unpack_from("<I", payload, len(payload) - 22 + 16)[0]
    for offset in (8, central + 10):
        struct.pack_into("<H", payload, offset, 99)
    with pytest.raises(ValueError, match="compression"):
        review(bytes(payload))


def test_crc_corruption_and_bad_structure():
    payload = archive([("a", b"unique-data")])
    with pytest.raises(ValueError, match="content"):
        review(payload.replace(b"unique-data", b"broken-data"))
    with pytest.raises(ValueError, match="structure"):
        review(b"not a zip")


def test_bounds(monkeypatch):
    payload = archive([("a", b"123"), ("b", b"456")])
    with pytest.raises(ValueError, match="count"):
        review(archive([]))
    monkeypatch.setattr(module, "MAX_MEMBERS", 1)
    with pytest.raises(ValueError, match="count"):
        review(payload)
    monkeypatch.setattr(module, "MAX_MEMBERS", 2)
    monkeypatch.setattr(module, "MAX_MEMBER_BYTES", 2)
    with pytest.raises(ValueError, match="member size"):
        review(payload)
    monkeypatch.setattr(module, "MAX_MEMBER_BYTES", 3)
    monkeypatch.setattr(module, "MAX_EXPANDED_BYTES", 5)
    with pytest.raises(ValueError, match="expanded size"):
        review(payload)
    monkeypatch.setattr(module, "MAX_ARCHIVE_BYTES", len(payload) - 1)
    with pytest.raises(ValueError, match="bounded"):
        review(payload)


def test_explicit_opt_in_and_immutable_bytes():
    payload = archive([("a", b"x")])
    with pytest.raises(PermissionError):
        review_zip_fixture(payload, development_mode=1)
    for value in (bytearray(payload), b"", "archive.zip", None):
        with pytest.raises(ValueError, match="synthetic ZIP bytes"):
            review(value)


@pytest.mark.parametrize("compression", [zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA, zipfile.ZIP_ZSTANDARD])
def test_forged_prefix_metadata_refused(compression):
    payload = bytearray(archive([("a.bin", b"abcd")], compression))
    central = payload.index(b"PK\x01\x02")
    for offset in (14, central + 16):
        struct.pack_into("<I", payload, offset, zlib.crc32(b"ab"))
    for offset in (22, central + 24):
        struct.pack_into("<I", payload, offset, 2)
    with pytest.raises(ValueError, match="stream|content|size"):
        review(bytes(payload))


def test_local_central_header_disagreement_refused():
    payload = bytearray(archive([("a.bin", b"abcd")]))
    struct.pack_into("<I", payload, 22, 3)
    with pytest.raises(ValueError, match="metadata mismatch"):
        review(bytes(payload))


def test_bzip2_never_uses_unbounded_zip_ext_file(monkeypatch):
    payload = archive([("a.bin", b"abc" * 4096), ("empty.txt", b"")],
                      zipfile.ZIP_BZIP2)
    real = bz2.BZ2Decompressor
    ceilings = []

    class RecordedDecoder:
        def __init__(self):
            self.inner = real()

        def decompress(self, data, *, max_length):
            ceilings.append(max_length)
            return self.inner.decompress(data, max_length=max_length)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    def forbidden(*args, **kwargs):
        pytest.fail("BZIP2 must not use ZipExtFile for decompression")

    monkeypatch.setattr(module.bz2, "BZ2Decompressor", RecordedDecoder)
    monkeypatch.setattr(zipfile.ZipFile, "open", forbidden)
    assert review(payload).expanded_bytes == 12288
    assert ceilings == [12289, 1]


def test_mixed_supported_compression_preserves_order():
    output = BytesIO()
    methods = (zipfile.ZIP_BZIP2, zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_LZMA, zipfile.ZIP_ZSTANDARD)
    with zipfile.ZipFile(output, "w") as book:
        for i, method in enumerate(methods):
            book.writestr(f"member{i}.bin", bytes([i]) * (i + 1),
                          compress_type=method)
    result = review(output.getvalue())
    assert [(m.name, m.data) for m in result.members] == [
        (f"member{i}.bin", bytes([i]) * (i + 1)) for i in range(len(methods))]


def replace_single_packed(payload, raw):
    """Rewrite only a generated fixture's packed bytes and matching offsets."""
    eocd = len(payload) - 22
    central = struct.unpack_from("<I", payload, eocd + 16)[0]
    name_len, extra_len = struct.unpack_from("<HH", payload, 26)
    start = 30 + name_len + extra_len
    result = bytearray(payload[:start] + raw + payload[central:])
    new_central = start + len(raw)
    struct.pack_into("<I", result, 18, len(raw))
    struct.pack_into("<I", result, new_central + 20, len(raw))
    struct.pack_into("<I", result, len(result) - 22 + 16, new_central)
    return bytes(result)


@pytest.mark.parametrize("raw", [bz2.compress(b"abc")[:-1],
                                bz2.compress(b"abc") + b"trailing",
                                bz2.compress(b"abc") + bz2.compress(b""),
                                bz2.compress(b"xyz")])
def test_bzip2_truncated_trailing_concatenated_or_wrong_content(raw):
    payload = archive([("a.bin", b"abc")], zipfile.ZIP_BZIP2)
    with pytest.raises(ValueError, match="stream|content|structure|size"):
        review(replace_single_packed(payload, raw))


def test_bzip2_packed_span_cannot_overlap_next_header(monkeypatch):
    payload = bytearray(archive([("a.bin", b"abc"), ("b.bin", b"def")],
                                zipfile.ZIP_BZIP2))
    central = struct.unpack_from("<I", payload, len(payload) - 22 + 16)[0]
    packed = struct.unpack_from("<I", payload, 18)[0]
    for offset in (18, central + 20):
        struct.pack_into("<I", payload, offset, packed + 1)

    def forbidden(*args, **kwargs):
        pytest.fail("Overlapping packed span must be rejected before decoding")

    monkeypatch.setattr(module.bz2, "BZ2Decompressor", forbidden)
    with pytest.raises(ValueError, match="bounds"):
        review(bytes(payload))


def test_duplicate_local_offsets_are_refused():
    payload = bytearray(archive([("a.bin", b"abc"), ("b.bin", b"def")],
                                zipfile.ZIP_BZIP2))
    first = struct.unpack_from("<I", payload, len(payload) - 22 + 16)[0]
    name_len, extra_len, comment_len = struct.unpack_from("<HHH", payload, first + 28)
    second = first + 46 + name_len + extra_len + comment_len
    assert payload[second:second + 4] == b"PK\x01\x02"
    struct.pack_into("<I", payload, second + 42, 0)
    with pytest.raises(ValueError, match="offset"):
        review(bytes(payload))


def test_bzip2_large_actual_output_with_forged_small_declaration():
    payload = bytearray(archive([("a.bin", b"a" * 1024 * 1024)],
                                zipfile.ZIP_BZIP2))
    central = struct.unpack_from("<I", payload, len(payload) - 22 + 16)[0]
    for offset in (14, central + 16):
        struct.pack_into("<I", payload, offset, zlib.crc32(b"a"))
    for offset in (22, central + 24):
        struct.pack_into("<I", payload, offset, 1)
    with pytest.raises(ValueError, match="stream|size"):
        review(bytes(payload))


def lzma_packed(data):
    payload = archive([("a.bin", data)], zipfile.ZIP_LZMA)
    start = 30 + sum(struct.unpack_from("<HH", payload, 26))
    packed = struct.unpack_from("<I", payload, 18)[0]
    return payload, payload[start:start + packed]


def test_lzma_explicit_output_and_dictionary_bounds(monkeypatch):
    payload = archive([("a.bin", b"abc" * 4096), ("empty.txt", b"")],
                      zipfile.ZIP_LZMA)
    real = lzma.LZMADecompressor
    calls = []

    class RecordedDecoder:
        def __init__(self, *, format, filters):
            assert format == lzma.FORMAT_RAW
            assert len(filters) == 1
            assert filters[0]["id"] == lzma.FILTER_LZMA1
            assert filters[0]["dict_size"] <= module.MAX_LZMA_DICTIONARY_BYTES
            self.inner = real(format=format, filters=filters)

        def decompress(self, data, *, max_length):
            calls.append(max_length)
            return self.inner.decompress(data, max_length=max_length)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    def forbidden(*args, **kwargs):
        pytest.fail("LZMA must not use the unbounded ZipExtFile path")

    monkeypatch.setattr(module.lzma, "LZMADecompressor", RecordedDecoder)
    monkeypatch.setattr(zipfile.ZipFile, "open", forbidden)
    assert review(payload).expanded_bytes == 12288
    assert calls == [12289, 1]


@pytest.mark.parametrize("mutation", ["version", "properties_size", "filter",
                                     "dictionary_high", "dictionary_low"])
def test_lzma_bad_properties_refused_before_decoder(monkeypatch, mutation):
    payload, packed = lzma_packed(b"abc")
    raw = bytearray(packed)
    if mutation == "version":
        raw[0] = 0
    elif mutation == "properties_size":
        raw[2] = 6
    elif mutation == "filter":
        raw[4] = 255
    else:
        struct.pack_into("<I", raw, 5, 0xffffffff if mutation == "dictionary_high" else 0)

    def forbidden(*args, **kwargs):
        pytest.fail("Invalid properties must not reach native decoder allocation")

    monkeypatch.setattr(module.lzma, "LZMADecompressor", forbidden)
    with pytest.raises(ValueError, match="header|properties|dictionary"):
        review(replace_single_packed(payload, raw))


@pytest.mark.parametrize("mutation", ["missing_end_flag", "encrypted", "descriptor",
                                     "local_central_disagreement"])
def test_lzma_requires_exact_end_marker_flags(mutation):
    original, _ = lzma_packed(b"abc")
    payload = bytearray(original)
    central = struct.unpack_from("<I", payload, len(payload) - 22 + 16)[0]
    flags = {"missing_end_flag": 0, "encrypted": 3, "descriptor": 10,
             "local_central_disagreement": 0}[mutation]
    struct.pack_into("<H", payload, 6, flags)
    if mutation != "local_central_disagreement":
        struct.pack_into("<H", payload, central + 8, flags)
    with pytest.raises(ValueError, match="flags|metadata mismatch"):
        review(bytes(payload))


@pytest.mark.parametrize("mutation", ["truncated", "trailing", "concatenated", "wrong_content"])
def test_lzma_requires_complete_exact_stream(mutation):
    payload, raw = lzma_packed(b"abc")
    if mutation == "truncated":
        raw = raw[:-1]
    elif mutation == "trailing":
        raw += b"trailing"
    elif mutation == "concatenated":
        raw += lzma_packed(b"")[1][9:]
    else:
        raw = lzma_packed(b"xyz")[1]
    with pytest.raises(ValueError, match="stream|content|structure|size"):
        review(replace_single_packed(payload, raw))


def test_lzma_forged_small_declaration_does_not_expand_full_stream():
    payload = bytearray(archive([("a.bin", b"a" * 1024 * 1024)],
                                zipfile.ZIP_LZMA))
    central = struct.unpack_from("<I", payload, len(payload) - 22 + 16)[0]
    for offset in (14, central + 16):
        struct.pack_into("<I", payload, offset, zlib.crc32(b"a"))
    for offset in (22, central + 24):
        struct.pack_into("<I", payload, offset, 1)
    with pytest.raises(ValueError, match="stream|size"):
        review(bytes(payload))


def zstd_packed(data):
    payload = archive([("a.bin", data)], zipfile.ZIP_ZSTANDARD)
    start = 30 + sum(struct.unpack_from("<HH", payload, 26))
    packed = struct.unpack_from("<I", payload, 18)[0]
    return payload, payload[start:start + packed]


def test_zstandard_explicit_output_and_window_bounds(monkeypatch):
    payload = archive([("a.bin", b"abc" * 4096), ("empty.txt", b"")],
                      zipfile.ZIP_ZSTANDARD)
    real = zstd.ZstdDecompressor
    calls = []

    class RecordedDecoder:
        def __init__(self, *, options):
            assert options == {zstd.DecompressionParameter.window_log_max: 23}
            self.inner = real(options=options)

        def decompress(self, data, *, max_length):
            calls.append(max_length)
            return self.inner.decompress(data, max_length=max_length)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    def forbidden(*args, **kwargs):
        pytest.fail("Zstandard must not use the unbounded ZipExtFile path")

    monkeypatch.setattr(module.zstd, "ZstdDecompressor", RecordedDecoder)
    monkeypatch.setattr(zipfile.ZipFile, "open", forbidden)
    assert review(payload).expanded_bytes == 12288
    assert calls == [12289, 1]


@pytest.mark.parametrize("mutation", ["magic", "skippable", "reserved", "dictionary",
                                     "oversized_window", "frame_size"])
def test_zstandard_rejects_header_before_decoder(monkeypatch, mutation):
    payload, packed = zstd_packed(b"abc")
    raw = bytearray(packed)
    assert not raw[4] & 0x20
    if mutation == "magic":
        raw[0] = 0
    elif mutation == "skippable":
        raw[:4] = b"\x50\x2a\x4d\x18"
    elif mutation == "reserved":
        raw[4] |= 8
    elif mutation == "dictionary":
        raw[4] |= 1
    elif mutation == "oversized_window":
        raw[5] = 0x70
    else:
        raw = zstd.compress(b"abcd")

    def forbidden(*args, **kwargs):
        pytest.fail("Invalid frame must not reach decoder allocation")

    monkeypatch.setattr(module.zstd, "ZstdDecompressor", forbidden)
    with pytest.raises(ValueError, match="header|flags|dictionary|window|size"):
        review(replace_single_packed(payload, raw))


@pytest.mark.parametrize("mutation", ["truncated", "trailing", "concatenated", "wrong_content"])
def test_zstandard_requires_exact_complete_frame(mutation):
    payload, raw = zstd_packed(b"abc")
    if mutation == "truncated":
        raw = raw[:-1]
    elif mutation == "trailing":
        raw += b"trailing"
    elif mutation == "concatenated":
        raw += zstd.compress(b"")
    else:
        raw = zstd.compress(b"xyz")
    with pytest.raises(ValueError, match="stream|content|structure|size"):
        review(replace_single_packed(payload, raw))


def test_zstandard_known_size_single_segment_is_valid():
    payload, _ = zstd_packed(b"abc")
    raw = zstd.compress(b"abc")
    assert raw[4] & 0x20
    assert review(replace_single_packed(payload, raw)).members[0].data == b"abc"


def test_zstandard_forged_small_declaration_is_bounded():
    payload = bytearray(archive([("a.bin", b"a" * 1024 * 1024)],
                                zipfile.ZIP_ZSTANDARD))
    central = struct.unpack_from("<I", payload, len(payload) - 22 + 16)[0]
    for offset in (14, central + 16):
        struct.pack_into("<I", payload, offset, zlib.crc32(b"a"))
    for offset in (22, central + 24):
        struct.pack_into("<I", payload, offset, 1)
    with pytest.raises(ValueError, match="stream|size"):
        review(bytes(payload))


def test_zstandard_deprecated_method_20_remains_unsupported():
    payload = bytearray(archive([("a.bin", b"abc")], zipfile.ZIP_ZSTANDARD))
    central = struct.unpack_from("<I", payload, len(payload) - 22 + 16)[0]
    for offset in (8, central + 10):
        struct.pack_into("<H", payload, offset, 20)
    with pytest.raises(ValueError, match="compression"):
        review(bytes(payload))


@pytest.mark.parametrize("mutation", ["prefix", "suffix", "archive_comment",
    "split_disk", "entry_count_mismatch", "central_size_mismatch", "central_offset_mismatch",
    "zip64_count"])
def test_exact_zip_end_record_and_envelope(mutation):
    payload = bytearray(archive([("a.bin", b"abc")]))
    end = len(payload) - 22
    if mutation == "prefix":
        payload = bytearray(b"unexpected prefix") + payload
    elif mutation == "suffix":
        payload += b"unexpected suffix"
    elif mutation == "archive_comment":
        struct.pack_into("<H", payload, end + 20, 3)
        payload += b"abc"
    elif mutation == "split_disk":
        struct.pack_into("<H", payload, end + 4, 1)
    elif mutation == "entry_count_mismatch":
        struct.pack_into("<H", payload, end + 8, 2)
    elif mutation == "central_size_mismatch":
        size = struct.unpack_from("<I", payload, end + 12)[0]
        struct.pack_into("<I", payload, end + 12, size - 1)
    elif mutation == "central_offset_mismatch":
        offset = struct.unpack_from("<I", payload, end + 16)[0]
        struct.pack_into("<I", payload, end + 16, offset + 1)
    else:
        struct.pack_into("<HH", payload, end + 8, 65535, 65535)
    with pytest.raises(ValueError, match="structure|count|bounds"):
        review(bytes(payload))


@pytest.mark.parametrize("field", ["extra", "comment"])
def test_generated_member_extra_or_comment_refused(field):
    info = zipfile.ZipInfo("a.bin")
    if field == "extra":
        info.extra = struct.pack("<HH", 0xaaaa, 0)
    else:
        info.comment = b"not in the fixture profile"
    with pytest.raises(ValueError, match="central directory"):
        review(archive([(info, b"abc")]))


def test_central_member_disk_refused():
    payload = bytearray(archive([("a.bin", b"abc")]))
    central = struct.unpack_from("<I", payload, len(payload) - 6)[0]
    struct.pack_into("<H", payload, central + 34, 1)
    with pytest.raises(ValueError, match="central directory"):
        review(bytes(payload))


def test_local_extra_refused_even_when_central_extra_is_empty():
    payload = bytearray(archive([("a.bin", b"abc")]))
    central = struct.unpack_from("<I", payload, len(payload) - 6)[0]
    start = 30 + struct.unpack_from("<H", payload, 26)[0]
    payload[start:start] = struct.pack("<HH", 0xaaaa, 0)
    struct.pack_into("<H", payload, 28, 4)
    struct.pack_into("<I", payload, len(payload) - 6, central + 4)
    with pytest.raises(ValueError, match="local member bounds"):
        review(bytes(payload))


@pytest.mark.parametrize("mutation", ["gap_before_central", "unreferenced_local", "shifted_prefix"])
def test_unreferenced_archive_bytes_refused(mutation):
    payload = bytearray(archive([("a.bin", b"abc")]))
    central = struct.unpack_from("<I", payload, len(payload) - 6)[0]
    if mutation == "shifted_prefix":
        prefix = b"preamble"
        payload = bytearray(prefix) + payload
        struct.pack_into("<I", payload, central + len(prefix) + 42, len(prefix))
        struct.pack_into("<I", payload, len(payload) - 6, central + len(prefix))
    else:
        extra = b"gap"
        if mutation == "unreferenced_local":
            hidden = archive([("hidden.bin", b"hidden")])
            hidden_central = struct.unpack_from("<I", hidden, len(hidden) - 6)[0]
            extra = hidden[:hidden_central]
        payload[central:central] = extra
        struct.pack_into("<I", payload, len(payload) - 6, central + len(extra))
    with pytest.raises(ValueError, match="bounds|offset"):
        review(bytes(payload))


def test_all_local_spans_validated_before_first_decoder(monkeypatch):
    payload = bytearray(archive([("a.bin", b"abc"), ("b.bin", b"def")], zipfile.ZIP_BZIP2))
    first_size = struct.unpack_from("<I", payload, 18)[0]
    second = 30 + sum(struct.unpack_from("<HH", payload, 26)) + first_size
    assert payload[second:second + 4] == b"PK\x03\x04"
    # The first member is valid. The second local header disagrees.
    struct.pack_into("<I", payload, second + 22, 2)

    def forbidden(*args, **kwargs):
        pytest.fail("All local spans must be validated before decoder allocation")

    monkeypatch.setattr(module.bz2, "BZ2Decompressor", forbidden)
    with pytest.raises(ValueError, match="metadata mismatch"):
        review(bytes(payload))


def test_reordered_central_entries_preserve_review_order():
    payload = archive([("a.bin", b"abc"), ("b.bin", b"def")], zipfile.ZIP_BZIP2)
    central = struct.unpack_from("<I", payload, len(payload) - 6)[0]
    first_len = 46 + sum(struct.unpack_from("<HHH", payload, central + 28))
    boundary = central + first_len
    reordered = payload[:central] + payload[boundary:-22] + payload[central:boundary] + payload[-22:]
    assert [(member.name, member.data) for member in review(reordered).members] == [
        ("b.bin", b"def"), ("a.bin", b"abc")]


def test_central_count_bounds_before_zipfile_allocation(monkeypatch):
    payload = archive([("a.bin", b"abc"), ("b.bin", b"def")])
    monkeypatch.setattr(module, "MAX_MEMBERS", 1)

    def forbidden(*args, **kwargs):
        pytest.fail("Oversized member count must be refused before ZipFile allocation")

    monkeypatch.setattr(module.zipfile, "ZipFile", forbidden)
    with pytest.raises(ValueError, match="count"):
        review(payload)
