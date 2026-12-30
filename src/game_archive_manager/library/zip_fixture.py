"""Bounded, in-memory ZIP review for caller-generated development fixtures.

Only flat ordinary ASCII filenames and stored/deflated/BZIP2/LZMA/Zstandard members are supported.
Only a single-disk, contiguous generated ZIP envelope, without extras or comments.
No filesystem paths, network access, archive extraction or production authority.
"""
from compression import zstd
from dataclasses import dataclass, field
from hashlib import sha256
from io import BytesIO
import bz2
import lzma
import re
import stat
import struct
import zipfile
import zlib

MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
MAX_MEMBER_BYTES = 8 * 1024 * 1024
MAX_EXPANDED_BYTES = 16 * 1024 * 1024
MAX_MEMBERS = 128
MAX_LZMA_DICTIONARY_BYTES = 8 * 1024 * 1024
MAX_ZSTD_WINDOW_LOG = 23
MAX_ZSTD_WINDOW_BYTES = 1 << MAX_ZSTD_WINDOW_LOG
_DEVICE = re.compile(r"(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])", re.I)
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ -]{0,119}\Z")


@dataclass(frozen=True)
class ZipMember:
    name: str
    byte_count: int
    sha256: str
    data: bytes = field(repr=False)


@dataclass(frozen=True)
class ZipReview:
    archive_sha256: str
    archive_bytes: int
    members: tuple[ZipMember, ...]

    @property
    def expanded_bytes(self):
        return sum(member.byte_count for member in self.members)


def _name(info):
    name = info.orig_filename
    if (name != info.filename or not _NAME.fullmatch(name)
            or name.endswith((".", " "))
            or _DEVICE.fullmatch(name.split(".", 1)[0].rstrip(" "))):
        raise ValueError("Unsafe or unsupported flat ZIP member name.")
    return name



def _decode_lzma(raw, size):
    # Deliberately narrow ZIP-LZMA fixture profile: the Python-generated
    # 9.4 SDK header, five LZMA1 properties and a required end marker.
    # Reject oversized dictionaries before constructing a native decoder.
    if len(raw) <= 9 or raw[:4] != bytes((9, 4, 5, 0)):
        raise ValueError("Unsupported ZIP LZMA fixture header.")
    prop = raw[4]
    lc, lp, pb = prop % 9, (prop // 9) % 5, prop // 45
    dictionary = int.from_bytes(raw[5:9], "little")
    if pb > 4 or lc + lp > 4:
        raise ValueError("Unsupported ZIP LZMA filter properties.")
    if not 4096 <= dictionary <= MAX_LZMA_DICTIONARY_BYTES:
        raise ValueError("ZIP LZMA dictionary outside fixture bounds.")
    decoder = lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=[{
        "id": lzma.FILTER_LZMA1, "dict_size": dictionary,
        "lc": lc, "lp": lp, "pb": pb,
    }])
    actual = decoder.decompress(raw[9:], max_length=size + 1)
    if not decoder.eof or decoder.unused_data:
        raise ValueError("ZIP LZMA stream does not end at declared bounds.")
    return actual


def _decode_zstandard(raw, size):
    # Only one ordinary frame (ZIP method 93), with no external dictionary,
    # skippable frames or oversized window. Check the header before creating
    # a decoder, and independently enforce the native window ceiling.
    if len(raw) < 6 or raw[:4] != b"\x28\xb5\x2f\xfd":
        raise ValueError("Unsupported ZIP Zstandard frame header.")
    descriptor = raw[4]
    if descriptor & 0x1b:
        raise ValueError("Unsupported ZIP Zstandard frame flags or dictionary.")
    info = zstd.get_frame_info(raw)
    if info.dictionary_id:
        raise ValueError("ZIP Zstandard dictionaries are not supported.")
    if info.decompressed_size is not None and info.decompressed_size != size:
        raise ValueError("ZIP Zstandard frame size mismatch.")
    if descriptor & 0x20:
        window = info.decompressed_size
        if window is None:
            raise ValueError("Missing ZIP Zstandard single-segment size.")
    else:
        wd = raw[5]
        base = 1 << ((wd >> 3) + 10)
        window = base + (base >> 3) * (wd & 7)
    if window > MAX_ZSTD_WINDOW_BYTES:
        raise ValueError("ZIP Zstandard window outside fixture bounds.")
    decoder = zstd.ZstdDecompressor(options={
        zstd.DecompressionParameter.window_log_max: MAX_ZSTD_WINDOW_LOG,
    })
    actual = decoder.decompress(raw, max_length=size + 1)
    if not decoder.eof or decoder.unused_data:
        raise ValueError("ZIP Zstandard stream does not end at declared bounds.")
    return actual


def _envelope(payload):
    # The generated-fixture profile has exactly one ordinary EOCD at EOF.
    # Check the declared entry count before ZipFile can allocate info objects,
    # and reject prepended, trailing, split, ZIP64 or unreferenced records.
    end = len(payload) - 22
    if end < 0:
        raise ValueError("Invalid ZIP structure: missing end record.")
    signature, disk, cd_disk, disk_count, count, cd_size, cd_offset, comment = (
        struct.unpack_from("<4s4H2IH", payload, end))
    if (signature != b"PK\x05\x06" or disk or cd_disk or disk_count != count
            or comment or cd_offset + cd_size != end):
        raise ValueError("Invalid ZIP structure: unsupported end record or envelope.")
    if not 0 < count <= MAX_MEMBERS:
        raise ValueError("ZIP member count outside fixture bounds.")
    cursor, records = cd_offset, []
    for _ in range(count):
        if cursor + 46 > end:
            raise ValueError("Invalid ZIP central directory bounds.")
        fields = struct.unpack_from("<4s6H3I5H2I", payload, cursor)
        signature, name_len, extra_len, comment_len, start_disk, local_offset = (
            fields[0], fields[10], fields[11], fields[12], fields[13], fields[16])
        if signature != b"PK\x01\x02" or extra_len or comment_len or start_disk:
            raise ValueError("Unsupported ZIP central directory structure or metadata.")
        next_cursor = cursor + 46 + name_len
        if not name_len or next_cursor > end:
            raise ValueError("Invalid ZIP central directory name bounds.")
        records.append((local_offset, payload[cursor + 46:next_cursor]))
        cursor = next_cursor
    if cursor != end:
        raise ValueError("ZIP central directory count or bounds mismatch.")
    return cd_offset, tuple(records)


def _local_span(payload, info, limit):
    offset = info.header_offset
    if not 0 <= offset <= limit - 30:
        raise ValueError("Invalid ZIP local header offset.")
    signature, _, flags, method, _, _, crc, packed, size, name_len, extra_len = (
        struct.unpack_from("<4s5H3I2H", payload, offset))
    if (signature != b"PK\x03\x04" or flags != info.flag_bits
            or method != info.compress_type or crc != info.CRC
            or packed != info.compress_size or size != info.file_size):
        raise ValueError("ZIP local and central header metadata mismatch.")
    name_start = offset + 30
    start = name_start + name_len + extra_len
    end = start + packed
    if (extra_len or end != limit or payload[name_start:name_start + name_len]
            != info.filename.encode("ascii")):
        raise ValueError("Invalid ZIP local member bounds, extra data or name.")
    return start, end


def _verify_stream(raw, info, data):
    # Independently verify the complete compressed stream, not only the
    # declared prefix. Every member span has already been structurally checked.
    method, size, crc = info.compress_type, info.file_size, info.CRC
    if method == zipfile.ZIP_STORED:
        actual = raw
    elif method == zipfile.ZIP_BZIP2:
        # ZipExtFile's BZIP2 decompression is not bounded by the requested
        # read size. Decode the exact packed span ourselves with an explicit
        # output ceiling, never allocating the claimed expanded stream first.
        decoder = bz2.BZ2Decompressor()
        actual = decoder.decompress(raw, max_length=size + 1)
        if not decoder.eof or decoder.unused_data:
            raise ValueError("ZIP BZIP2 stream does not end at declared bounds.")
    elif method == zipfile.ZIP_LZMA:
        actual = _decode_lzma(raw, size)
    elif method == zipfile.ZIP_ZSTANDARD:
        actual = _decode_zstandard(raw, size)
    else:
        decoder = zlib.decompressobj(-zlib.MAX_WBITS)
        actual = decoder.decompress(raw, size + 1)
        if not decoder.eof or decoder.unconsumed_tail or decoder.unused_data:
            raise ValueError("ZIP compressed stream does not end at declared bounds.")
    if (len(actual) != size or (data is not None and actual != data)
            or zlib.crc32(actual) != crc):
        raise ValueError("ZIP complete member content or size mismatch.")
    return actual


def review_zip_fixture(payload, *, development_mode=False):
    """Validate every member and digest before any worker can write output."""
    if development_mode is not True:
        raise PermissionError("Explicit development-only ZIP review required.")
    if type(payload) is not bytes or not 0 < len(payload) <= MAX_ARCHIVE_BYTES:
        raise ValueError("Nonempty bounded immutable synthetic ZIP bytes required.")
    central_offset, records = _envelope(payload)
    try:
        with zipfile.ZipFile(BytesIO(payload), "r") as archive:
            infos = archive.infolist()
            if len(infos) != len(records) or archive.start_dir != central_offset:
                raise ValueError("ZIP central directory parser disagreement.")
            names, total = set(), 0
            for info, (offset, raw_name) in zip(infos, records):
                name = _name(info)
                if info.header_offset != offset or raw_name != name.encode("ascii"):
                    raise ValueError("ZIP central directory name or offset disagreement.")
                key = name.lower()
                if key in names:
                    raise ValueError("ZIP member name collision.")
                names.add(key)
                lzma_member = info.compress_type == zipfile.ZIP_LZMA
                allowed_flags = 0x802 if lzma_member else 0x800
                if (info.is_dir() or info.external_attr & 0x18
                        or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG)
                        or info.flag_bits & ~allowed_flags
                        or (lzma_member and not info.flag_bits & 0x2)
                        or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED,
                                                      zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA,
                                                      zipfile.ZIP_ZSTANDARD)):
                    raise ValueError("Unsupported ZIP member type, flags or compression.")
                if not 0 <= info.file_size <= MAX_MEMBER_BYTES:
                    raise ValueError("ZIP member size outside fixture bounds.")
                total += info.file_size
                if total > MAX_EXPANDED_BYTES:
                    raise ValueError("ZIP expanded size outside fixture bounds.")
            # Bound manually decoded member spans by the next local header
            # and the central directory, including archives with reordered
            # central entries. Do not trust a packed size that overlaps them.
            offsets = sorted(info.header_offset for info in infos)
            if (len(set(offsets)) != len(offsets)
                    or not 0 == offsets[0] <= offsets[-1] < archive.start_dir <= len(payload)):
                raise ValueError("Invalid or overlapping ZIP member offsets.")
            limits = dict(zip(offsets, offsets[1:] + [archive.start_dir]))
            # Validate every local span before invoking any decoder. No gaps,
            # hidden local members or unreferenced data are allowed.
            spans = tuple(_local_span(payload, info, limits[info.header_offset])
                          for info in infos)
            members = []
            for info, (start, end) in zip(infos, spans):
                raw = payload[start:end]
                if info.compress_type in (zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA,
                                          zipfile.ZIP_ZSTANDARD):
                    data = _verify_stream(raw, info, None)
                else:
                    with archive.open(info) as stream:
                        data = stream.read(info.file_size + 1)
                        if len(data) != info.file_size or stream.read(1):
                            raise ValueError("ZIP member size mismatch.")
                    _verify_stream(raw, info, data)
                members.append(ZipMember(info.filename, len(data), sha256(data).hexdigest(), data))
    except (zipfile.BadZipFile, NotImplementedError, RuntimeError, OSError, EOFError, zlib.error, lzma.LZMAError, zstd.ZstdError) as exc:
        raise ValueError("Invalid synthetic ZIP structure or content.") from exc
    return ZipReview(sha256(payload).hexdigest(), len(payload), tuple(members))
