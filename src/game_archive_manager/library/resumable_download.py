"""Conditional HTTPS byte recovery for the owned application download job.

A durable checkpoint binds a strong origin validator, length and exact job
request to a flushed, hashed prefix. Never append on stale or unknown evidence.
An uncheckpointed tail may be truncated only after verifying the saved prefix
on the same ordinary file handle. Without supported validators, restart safely.
"""
import hashlib
import json
import os
import re
import stat
import time
import zipfile

from .authorized_transport import ResumeUnavailable, strong_etag
from .pipeline_archive import _CHUNK, _check_path, _read, _remove, _stream

_INTERVAL = 8 * 1024**2


def _binding(job):
    return hashlib.sha256(json.dumps([job.job_id, job.version_id, job.request],
                                     sort_keys=True, allow_nan=False).encode("utf8")).hexdigest()


def _load(path, job, maximum):
    value = _read(path)
    if (type(value) is not dict or set(value) != {"binding", "etag", "total", "offset", "sha256"}
            or value["binding"] != _binding(job) or not strong_etag(value["etag"])
            or not all(type(value[key]) is int for key in ("offset", "total"))
            or not 0 < value["offset"] <= value["total"] <= maximum
            or type(value["sha256"]) is not str
            or not re.fullmatch(r"[0-9a-f]{64}", value["sha256"])):
        raise ValueError("Partial download checkpoint identity or bounds changed")
    return value


def _save(path, prior, current):
    if path.exists() or path.is_symlink():
        if prior is None or _read(path) != prior:
            raise ValueError("Partial download checkpoint changed")
    elif prior is not None:
        raise ValueError("Partial download checkpoint disappeared")
    temporary = path.with_name(path.name + ".part")
    _remove(temporary)
    with temporary.open("x", encoding="utf8") as handle:
        json.dump(current, handle, sort_keys=True, allow_nan=False)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def _identity(handle, path):
    actual, visible = os.fstat(handle.fileno()), _check_path(path, file=True).stat()
    if (not stat.S_ISREG(actual.st_mode) or actual.st_nlink != 1
            or (actual.st_dev, actual.st_ino) != (visible.st_dev, visible.st_ino)):
        raise ValueError("Partial download file identity changed")
    return actual


def _prefix(handle, part, checkpoint):
    before = _identity(handle, part)
    offset = checkpoint["offset"]
    if before.st_size < offset:
        raise ValueError("Partial download shorter than checkpoint")
    digest = hashlib.sha256()
    handle.seek(0)
    remaining = offset
    while remaining:
        block = handle.read(min(remaining, _CHUNK))
        if not block:
            raise ValueError("Partial download truncated during verification")
        digest.update(block)
        remaining -= len(block)
    after = _identity(handle, part)
    if ((before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
            or digest.hexdigest() != checkpoint["sha256"]):
        raise ValueError("Partial download prefix differs from checkpoint")
    return digest


def _transfer(stages, job, part, checkpoint_path, source, total, etag, prior=None):
    offset = prior["offset"] if prior else 0
    callback = stages._progress_for(job)
    with stages.download_reservation(job, total-offset) as claim:
        if prior:
            _check_path(part, file=True)
        with part.open("r+b" if prior else "xb", buffering=0) as out:
            digest = _prefix(out, part, prior) if prior else hashlib.sha256()
            if prior:
                out.truncate(offset)
                out.seek(offset)
            count, last = offset, time.monotonic()
            if callback:
                callback(count, total)
            while block := source.read(_CHUNK):
                if count+len(block) > total:
                    raise ValueError("Payload exceeded authorized representation size")
                _identity(out, part)
                claim.write(out, block)
                digest.update(block)
                count += len(block)
                if count < total and (prior is None or count-prior["offset"] >= _INTERVAL):
                    out.flush()
                    os.fsync(out.fileno())
                    if _identity(out, part).st_size != count:
                        raise ValueError("Partial download size changed")
                    current = {"binding": _binding(job), "etag": etag, "total": total,
                               "offset": count, "sha256": digest.hexdigest()}
                    _save(checkpoint_path, prior, current)
                    prior = current
                if callback and time.monotonic()-last >= .5:
                    callback(count, total)
                    last = time.monotonic()
            if count != total:
                raise ValueError("Incomplete conditional representation")
            out.flush()
            os.fsync(out.fileno())
            if _identity(out, part).st_size != total:
                raise ValueError("Completed partial download size changed")
            _save(checkpoint_path, prior, {"binding": _binding(job), "etag": etag, "total": total,
                                           "offset": count, "sha256": digest.hexdigest()})
    if callback:
        callback(count, total)
    return {"size": count, "sha256": digest.hexdigest()}


def download_part(stages, job, part):
    expected_size = job.request.get("expected_download_bytes")
    if expected_size is not None and (type(expected_size) is not int or not 0 < expected_size <= stages.max_download):
        raise ValueError("Invalid expected download size")
    checkpoint_path = part.with_name(".gam-resume.json")
    if checkpoint_path.exists() or checkpoint_path.is_symlink():
        checkpoint = _load(checkpoint_path, job, stages.max_download)
        if expected_size is not None and checkpoint["total"] != expected_size:
            raise ValueError("Saved representation differs from expected download size")
        _check_path(part, file=True)
        with part.open("rb", buffering=0) as handle:
            digest = _prefix(handle, part, checkpoint)
            full = checkpoint["offset"] == checkpoint["total"]
            if full:
                if _identity(handle, part).st_size != checkpoint["total"]:
                    raise ValueError("Completed partial has unexpected trailing bytes")
                expected = job.request.get("expected_zip_sha256")
                if (expected is None or digest.hexdigest() == expected.lower()) and zipfile.is_zipfile(part):
                    return {"size": checkpoint["total"], "sha256": digest.hexdigest()}
                # A fully transferred but invalid archive may be refreshed on
                # an explicit retry, rather than reusing known-bad bytes forever.
        if not full and stages.resume_source is not None:
            try:
                source = stages.resume_source(job, offset=checkpoint["offset"],
                                              total=checkpoint["total"], etag=checkpoint["etag"])
            except ResumeUnavailable:
                pass
            else:
                with source:
                    if (getattr(source, "length", None) != checkpoint["total"]-checkpoint["offset"]
                            or getattr(source, "etag", None) != checkpoint["etag"]):
                        raise ValueError("Range source does not match the saved representation")
                    return _transfer(stages, job, part, checkpoint_path, source,
                                     checkpoint["total"], checkpoint["etag"], checkpoint)
        # Only an unsupported conditional range (or no adapter) permits
        # restarting a validated owned partial. Malformed evidence fails closed.
        _remove(checkpoint_path)
    _remove(part)
    with stages.open_source(job) as source:
        total = getattr(source, "length", None)
        if total is not None and (type(total) is not int or not 0 < total <= stages.max_download):
            raise ValueError("Invalid declared download size")
        if expected_size is not None:
            if total is not None and total != expected_size:
                raise ValueError("Source differs from expected download size")
            if total is None:
                with stages.download_reservation(job, expected_size) as claim:
                    return _stream(source, part, stages.max_download, total=expected_size,
                                   progress=stages._progress_for(job), writer=claim.write)
        etag = getattr(source, "etag", None)
        if stages.resume_source is not None and total is not None and strong_etag(etag):
            return _transfer(stages, job, part, checkpoint_path, source, total, etag)
        with stages.download_reservation(job, total or 0) as claim:
            return _stream(source, part, stages.max_download, total=total,
                           progress=stages._progress_for(job), writer=claim.write)
