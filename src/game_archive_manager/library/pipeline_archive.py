"""Verified single-file ZIP acquisition handlers for the persistent pipeline.

The caller must authorize both owned roots, source opener, and registration
callback. No implicit discovery or access to existing games. The callback must
be idempotent and must return only after a durable library registration.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import time
import zipfile

_CHUNK = 1024 * 1024
_ID = re.compile(r"[0-9a-f]{32}")
_WINDOWS_RESERVED = re.compile(r"(?i)^(CON|CONIN\$|CONOUT\$|PRN|AUX|NUL|COM[1-9¹²³]|LPT[1-9¹²³])(?:\.|$)")


def _check_path(path, *, file=False):
    """Do not follow reparse points, symlinks or multiply-linked payloads."""
    path = Path(path).absolute()
    for node in (path, *path.parents):
        try:
            info = node.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise ValueError(f"Linked path not allowed: {node}")
    if file:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Expected an exclusively linked regular file")
    return path


def _owned_directory(root, job_id, role):
    if not _ID.fullmatch(job_id):
        raise ValueError("Invalid pipeline job ID")
    root = _check_path(root)
    if not root.is_dir():
        raise ValueError("Authorized destination must already exist")
    directory = root / job_id
    marker = directory / ".gam-owner.json"
    owner = {"job_id": job_id, "role": role}
    try:
        directory.mkdir()
    except FileExistsError:
        _check_path(directory)
        if not directory.is_dir() or _read(marker) != owner:
            raise ValueError("Job directory does not have the expected owner")
    else:
        _write(marker, owner)
    return directory


def _read(path):
    _check_path(path, file=True)
    if path.stat().st_size > 2 * 1024 * 1024:
        raise ValueError("Receipt is oversized")
    return json.loads(path.read_text(encoding="utf-8"))


def _remove(path):
    if path.exists() or path.is_symlink():
        _check_path(path, file=True)
        path.unlink()


def _write(path, value):
    if path.exists() or path.is_symlink():
        if _read(path) != value:
            raise ValueError("Conflicting existing receipt")
        return
    temporary = path.with_name(path.name + ".part")
    _remove(temporary)
    with temporary.open("x", encoding="utf-8") as out:
        json.dump(value, out, sort_keys=True, allow_nan=False)
        out.flush()
        os.fsync(out.fileno())
    if path.exists():
        raise ValueError("Receipt appeared during write")
    os.replace(temporary, path)


def _stream(source, path, maximum, *, total=None, progress=None, allow_empty=False, writer=None):
    digest = hashlib.sha256()
    count = 0
    last = time.monotonic()
    if progress is not None:
        progress(0, total)
    with path.open("xb", buffering=0) as out:
        while block := source.read(_CHUNK):
            count += len(block)
            if count > maximum:
                raise ValueError("Payload exceeds authorized size bound")
            if total is not None and count > total:
                raise ValueError("Payload exceeded its declared size")
            digest.update(block)
            if (out.write(block) if writer is None else writer(out, block)) != len(block):
                raise OSError("Incomplete file write")
            if progress is not None and time.monotonic() - last >= .5:
                progress(count, total)
                last = time.monotonic()
        out.flush()
        os.fsync(out.fileno())
    if (not count and not allow_empty) or (total is not None and count != total):
        raise ValueError("Empty payload or declared-size mismatch")
    if progress is not None:
        progress(count, total)
    return {"size": count, "sha256": digest.hexdigest()}


def _evidence(path, *, allow_empty=False):
    _check_path(path, file=True)
    before = path.stat()
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(_CHUNK):
            digest.update(block)
    after = path.stat()
    if ((before.st_size, before.st_mtime_ns, before.st_ino) !=
            (after.st_size, after.st_mtime_ns, after.st_ino) or (not after.st_size and not allow_empty)):
        raise ValueError("Payload changed during verification or is empty")
    return {"size": after.st_size, "sha256": digest.hexdigest()}


def _verify(path, evidence, *, allow_empty=False):
    if _evidence(path, allow_empty=allow_empty) != evidence:
        raise ValueError("Payload differs from committed verification evidence")


def _promote(part, final, evidence):
    if final.exists() or final.is_symlink():
        _verify(final, evidence)
        if part.exists() or part.is_symlink():
            _verify(part, evidence)
            _remove(part)
        return
    _verify(part, evidence)
    # On Windows rename will not replace a pre-existing destination. All paths
    # remain inside an exclusively owned job directory.
    part.rename(final)
    _verify(final, evidence)


def _safe_name(name):
    return (isinstance(name, str) and bool(name)
            and name == PurePosixPath(name).name and name not in (".", "..")
            and not any(c in name for c in '\\\\/:*?"<>|')
            and name[-1] not in ". " and not any(ord(c) < 32 for c in name)
            and not _WINDOWS_RESERVED.match(name) and len(name) <= 180
            and not name.casefold().startswith(".gam-")
            and not name.casefold().endswith(".part"))


def _verify_output(path, evidence):
    if evidence.get("kind") == "manifest":
        from .archive_manifest import verify_manifest
        return verify_manifest(path, evidence)
    return _verify(path, evidence)


class ArchiveStages:
    def __init__(self, *, staging_root, destination_root, open_source, register,
                 max_download_bytes, max_extracted_bytes, progress=None, capacity=None, resume_source=None):
        self.staging = _check_path(staging_root)
        self.destination = _check_path(destination_root)
        if self.staging == self.destination:
            raise ValueError("Use distinct download staging and final destination roots")
        if not all(p.is_dir() for p in (self.staging, self.destination)):
            raise ValueError("Authorized roots must already exist")
        if not callable(open_source) or not callable(register):
            raise ValueError("Explicit source and registration callbacks required")
        if min(max_download_bytes, max_extracted_bytes) <= 0:
            raise ValueError("Explicit positive size bounds required")
        self.open_source = open_source
        self.resume_source = resume_source
        self.register = register
        self.max_download = max_download_bytes
        self.max_extracted = max_extracted_bytes
        self.progress = progress
        from .runtime_capacity import RuntimeCapacityGate
        self.capacity = RuntimeCapacityGate() if capacity is None else capacity
        self.synchronized_shared = False

    def download_reservation(self, job, amount):
        from .runtime_capacity import DEFAULT_OVERHEAD
        overhead = DEFAULT_OVERHEAD
        if self.synchronized_shared:
            expected = job.request.get("expected_extracted_bytes", self.max_extracted)
            if type(expected) is not int or not 0 < expected <= self.max_extracted:
                raise ValueError("Expected extracted size exceeds authorized output limit")
            # Unknown expansion and compressed length reserve the configured
            # maxima rather than guessing. Actual extraction is checked again.
            overhead += expected + (expected * 3 + 9)//10
            amount = amount or self.max_download
        return self.capacity.reserve(self.staging, "download", amount, overhead=overhead)

    def output_overhead(self, amount, metadata):
        return metadata + ((amount * 3 + 9)//10 if self.synchronized_shared else 0)

    def _progress_for(self, job):
        return None if self.progress is None else lambda done, total: self.progress(job, done, total)

    def download(self, job):
        folder = _owned_directory(self.staging, job.job_id, "download")
        final, part, receipt = (folder / item for item in
                                ("payload.zip", "payload.zip.part", ".gam-download.json"))
        if receipt.exists():
            evidence = _read(receipt)
            expected_size = job.request.get("expected_download_bytes")
            if expected_size is not None and (type(expected_size) is not int or not 0 < expected_size <= self.max_download
                                              or evidence.get("size") != expected_size):
                raise ValueError("Download receipt differs from expected size")
            _promote(part, final, evidence)
        else:
            if final.exists() or final.is_symlink():
                raise ValueError("Unrecorded completed download; review required")
            from .resumable_download import download_part
            evidence = download_part(self, job, part)
            expected = job.request.get("expected_zip_sha256")
            if expected is not None and evidence["sha256"] != expected.lower():
                raise ValueError("Download does not match authorized source digest")
            if not zipfile.is_zipfile(part):
                raise ValueError("Download is not a ZIP archive")
            _write(receipt, evidence)
            _promote(part, final, evidence)
        # Only after the verified final archive/receipt is durable.
        _remove(folder / ".gam-resume.json")
        _remove(folder / ".gam-resume.json.part")
        return evidence

    def extract(self, job):
        incoming = job.receipts["download"]
        folder = _owned_directory(self.staging, job.job_id, "download")
        archive_path = folder / "payload.zip"
        if _read(folder / ".gam-download.json") != incoming:
            raise ValueError("Download receipt differs from ledger")
        out = _owned_directory(self.destination, job.job_id, "extract")
        receipt_path = out / ".gam-extract.json"
        registration_path = out / ".gam-register.json"
        partial = out / ".gam-payload.part"
        from .archive_manifest import plan_members, extract_manifest, promote_manifest
        multi_partial = out / ".gam-files.part"
        if receipt_path.exists():
            receipt = _read(receipt_path)
            name, evidence = receipt["name"], receipt["evidence"]
            if not _safe_name(name) or (evidence.get("kind") == "manifest" and name != "files"):
                raise ValueError("Invalid recorded output name")
            final = out / name
            if evidence.get("kind") == "manifest":
                promote_manifest(multi_partial, final, evidence)
            else:
                _promote(partial, final, evidence)
        else:
            _verify(archive_path, incoming)
            with zipfile.ZipFile(archive_path) as archive:
                plan = plan_members(archive, self.max_extracted)
                if plan.single_root_file:
                    name, info = plan.files[0]
                    final = out / name
                    if final.exists() or final.is_symlink():
                        raise ValueError("Unrecorded output; review required")
                    _remove(partial)
                    with self.capacity.reserve(self.destination, "extract", info.file_size,
                                               overhead=self.output_overhead(info.file_size, 1024**2)) as claim:
                        with archive.open(info) as source:
                            evidence = _stream(source, partial, self.max_extracted, total=info.file_size,
                                               progress=self._progress_for(job), writer=claim.write)
                else:
                    name, final = "files", out / "files"
                    if final.exists() or final.is_symlink():
                        raise ValueError("Unrecorded output directory; review required")
                    from .archive_manifest import _clear_owned_partial
                    _clear_owned_partial(multi_partial, plan.directories, [name for name, _ in plan.files])
                    overhead = max(1024**2, 4096*(len(plan.files)+len(plan.directories)))
                    with self.capacity.reserve(self.destination, "extract", plan.total_bytes, overhead=self.output_overhead(plan.total_bytes, overhead)) as claim:
                        evidence = extract_manifest(archive, plan, multi_partial, self._progress_for(job),
                                                    writer=claim.write)
            _verify(archive_path, incoming)
            receipt = {"name": name, "evidence": evidence, "download": incoming}
            _write(receipt_path, receipt)
            if evidence.get("kind") == "manifest":
                promote_manifest(multi_partial, final, evidence)
            else:
                _promote(partial, final, evidence)
        if receipt["download"] != incoming:
            raise ValueError("Extraction evidence belongs to a different download")
        _verify_output(final, evidence)
        # Recheck even on recovery, so a crash or changed database cannot turn
        # a stale registration receipt into permission to delete the ZIP.
        registration = self.register(job, final, evidence)
        if not isinstance(registration, dict) or not registration:
            raise ValueError("Durable library registration was not confirmed")
        record = {"extraction": receipt, "registration": registration}
        _write(registration_path, record)
        _verify_output(final, evidence)
        if archive_path.exists() or archive_path.is_symlink():
            _verify(archive_path, incoming)
            _remove(archive_path)
        return record


class DigitalRegistration:
    """Adapt the current library's no-overwrite acquisition registration."""
    def __init__(self, digital_archive):
        self.digital_archive = digital_archive

    def __call__(self, job, path, evidence):
        identity = (tuple(job.request[field] for field in ("title", "platform", "edition"))
                    if all(field in job.request for field in ("title", "platform", "edition"))
                    else None)
        if evidence.get("kind") == "manifest":
            row = self.digital_archive.register_manifest(job.version_id, path, evidence,
                                                         acquisition_identity=identity)
        else:
            row = self.digital_archive.verify_file(
                job.version_id, path, expected_sha256=evidence["sha256"], acquisition=True,
                acquisition_identity=identity)
        if (row["origin"] != "application" or row["size_bytes"] != evidence["size"]
                or row["sha256"] != evidence["sha256"]):
            raise ValueError("Library registration differs from extracted evidence")
        return {"version_id": job.version_id, "size": row["size_bytes"],
                "sha256": row["sha256"]}


def reconcile_relocated_registration(digital_archive, job, destination):
    """Rebind a previously registered, unchanged output after an explicit move.

    Never scan former paths or infer identity by filename alone. Both the
    ledger's committed extraction receipt and the owned destination's exact
    extraction/registration receipts must agree with the existing record.
    """
    imported = job.receipts.get("extract")
    if imported is None:
        return False
    folder = _check_path(destination / job.job_id)
    if _read(folder / ".gam-owner.json") != {"job_id": job.job_id, "role": "extract"}:
        raise ValueError("Relocated output owner does not match the queue")
    if _read(folder / ".gam-register.json") != imported:
        raise ValueError("Relocated registration receipt differs from the queue")
    receipt = imported["extraction"]
    if _read(folder / ".gam-extract.json") != receipt or not _safe_name(receipt["name"]):
        raise ValueError("Relocated extraction receipt differs from the queue")
    path = folder / receipt["name"]
    evidence = receipt["evidence"]
    current = digital_archive.get_record(job.version_id)
    if not current or current["origin"] != "application":
        raise ValueError("Historical registration is missing")
    old = Path(current["file_path"])
    if old == path:
        return False
    if (old.name != path.name or old.parent.name != job.job_id
            or current["sha256"] != evidence["sha256"]
            or current["size_bytes"] != evidence["size"]
            or imported["registration"] != {"version_id": job.version_id,
                                              "size": evidence["size"], "sha256": evidence["sha256"]}):
        raise ValueError("Prior registration does not match the committed job")
    _verify_output(path, evidence)
    if evidence.get("kind") == "manifest":
        digital_archive.register_manifest(job.version_id, path, evidence, relocate_from=old)
    else:
        digital_archive.verify_file(job.version_id, path, expected_sha256=evidence["sha256"],
                                    acquisition=True, relocate_from=old)
    return True
