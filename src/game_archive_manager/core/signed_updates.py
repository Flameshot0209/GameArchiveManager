"""Account-independent signed update descriptors and exact, bounded staging.

The bundled release trust root must be provisioned by the release owner.
A GitHub tag or TLS response alone is never authority to install executable code.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import zipfile
from uuid import uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .portable_bootstrap import canonical, check_path, verify_payload

_MAX_METADATA = 16 * 1024
_MAX_ASSET = 1024**3
_HEX = re.compile(r"[0-9a-f]{64}")
_VERSION = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")


@dataclass(frozen=True)
class VerifiedRelease:
    version: str
    edition: str
    url: str
    size: int
    sha256: str
    runtime_manifest_sha256: str
    expires: datetime
    signed_bytes: bytes
    signature: bytes


def _version(value):
    match = _VERSION.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("Only stable numeric release versions are supported")
    return tuple(map(int, match.groups()))


def verify_release(raw, signature, *, public_key, current, edition, permits, now=None):
    """Authenticate exact canonical bytes before interpreting an update."""
    if (type(raw) is not bytes or not 0 < len(raw) <= _MAX_METADATA
            or type(signature) is not bytes or len(signature) != 64
            or type(public_key) is not bytes or len(public_key) != 32):
        raise ValueError("Missing or malformed release trust evidence")
    try:
        Ed25519PublicKey.from_public_bytes(public_key).verify(signature, raw)
    except InvalidSignature as exc:
        raise ValueError("Update metadata signature is invalid") from exc
    data = json.loads(raw.decode("ascii"))
    keys = {"format", "application", "version", "edition", "url", "size",
            "sha256", "runtime_manifest_sha256", "expires"}
    if (type(data) is not dict or set(data) != keys or canonical(data) != raw
            or type(data["format"]) is not int or data["format"] != 1
            or data["application"] != "Game Archive Manager"
            or edition not in {"standard", "portable"} or data["edition"] != edition
            or _version(data["version"]) <= _version(current)
            or type(data["size"]) is not int or not 0 < data["size"] <= _MAX_ASSET
            or not all(isinstance(data[key], str) and _HEX.fullmatch(data[key])
                       for key in ("sha256", "runtime_manifest_sha256"))
            or not isinstance(data["url"], str) or len(data["url"]) > 2048
            or not data["url"].startswith("https://") or not permits(data["url"])):
        raise ValueError("Signed release is incompatible, stale, or outside the approved distribution scope")
    expires = datetime.strptime(data["expires"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc) if now is None else now
    if now.tzinfo is None or expires <= now:
        raise ValueError("Signed release metadata expired")
    return VerifiedRelease(data["version"], edition, data["url"], data["size"], data["sha256"],
                           data["runtime_manifest_sha256"], expires, raw, signature)


def stage_release(root, release, *, public_key, current, edition, permits, open_source, confirmed=False, now=None):
    """Fetch only authorized signed bytes into a fresh owned stage.

    Reauthenticate the descriptor rather than trusting a caller-built dataclass.
    Never overwrite an existing file or unpack/execute an unverified payload.
    """
    if confirmed is not True:
        raise PermissionError("Explicit update staging confirmation required")
    if type(release) is not VerifiedRelease:
        raise ValueError("An authenticated release descriptor is required")
    actual = verify_release(release.signed_bytes, release.signature, public_key=public_key,
                            current=current, edition=edition, permits=permits, now=now)
    if release != actual:
        raise ValueError("Release descriptor changed after authentication")
    root = check_path(root)
    stage = root / f"gam-update-{uuid4().hex}"
    stage.mkdir()
    identity = stage.stat()
    payload = stage / "update.zip"
    size = 0
    digest = sha256()
    # On failure, retain bounded evidence. No retry can overwrite this directory.
    with open_source(release.url, max_bytes=release.size) as source, payload.open("xb") as output:
        while block := source.read(min(1024 * 1024, release.size - size + 1)):
            if type(block) is not bytes:
                raise ValueError("Invalid update response bytes")
            size += len(block)
            if size > release.size:
                raise ValueError("Update exceeds signed size")
            output.write(block)
            digest.update(block)
        output.flush()
        os.fsync(output.fileno())
    current_stage = check_path(stage).stat()
    check_path(payload, file=True)
    if ((current_stage.st_dev, current_stage.st_ino) != (identity.st_dev, identity.st_ino)
            or size != release.size or digest.hexdigest() != release.sha256):
        raise ValueError("Update bytes do not match signed size and digest")
    # A receipt is created only after the full verification succeeds.
    with (stage / "release.json").open("xb") as output:
        output.write(release.signed_bytes)
        output.flush()
        os.fsync(output.fileno())
    with (stage / "release.sig").open("xb") as output:
        output.write(release.signature)
        output.flush()
        os.fsync(output.fileno())
    return payload

def unpack_verified_update(payload, *, public_key, current, edition, permits, now=None):
    """Reverify the signed package and stage only application-owned members.

    Runtime integrity is independently checked after extracting the signed ZIP.
    No live directory, launcher, library, or game destination is replaced here.
    """
    payload = check_path(payload, file=True)
    stage = payload.parent
    if payload.name != "update.zip" or not re.fullmatch(r"gam-update-[0-9a-f]{32}", stage.name):
        raise ValueError("Exact staged update directory required")
    metadata = check_path(stage / "release.json", file=True)
    proof = check_path(stage / "release.sig", file=True)
    if metadata.stat().st_size > _MAX_METADATA or proof.stat().st_size != 64:
        raise ValueError("Invalid staged release metadata bounds")
    release = verify_release(metadata.read_bytes(), proof.read_bytes(), public_key=public_key,
                             current=current, edition=edition, permits=permits, now=now)
    if set(stage.iterdir()) != {payload, metadata, proof}:
        raise ValueError("Unfamiliar staged update contents")
    return _unpack_authenticated_payload(payload, release)


def _unpack_authenticated_payload(payload, release):
    """Shared extraction for already authenticated update or companion metadata.

    Callers must authenticate their own purpose-specific signed descriptor first.
    Candidate creation never replaces a live package.
    """
    payload = check_path(payload, file=True)
    stage = payload.parent
    with payload.open("rb") as stream:
        before = os.fstat(stream.fileno())
        if before.st_size != release.size:
            raise ValueError("Staged update size changed")
        digest = sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        if digest.hexdigest() != release.sha256:
            raise ValueError("Staged update digest changed")
        stream.seek(0)
        with zipfile.ZipFile(stream) as archive:
            files = {}
            directories = set()
            seen = set()
            total = 0
            allowed = {"GAM.exe", "Launch-GAM.py", "Launch-GAM.cmd", "portable-manifest.json"}
            for entry in archive.infolist():
                name = entry.filename.rstrip("/")
                parts = name.split("/")
                folded = name.casefold()
                if (not name or len(name) > 512 or len(parts) > 30 or folded in seen
                        or any(not part or part in (".", "..") or part.endswith((".", " "))
                               or any(c in '<>:"|?*' or ord(c) < 32 for c in part) or "\\" in part
                               or re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", part)
                               for part in parts)
                        or (entry.external_attr >> 16 & 0o170000) not in (0, stat.S_IFREG, stat.S_IFDIR)
                        or entry.flag_bits & 1):
                    raise ValueError("Unsafe update ZIP member")
                seen.add(folded)
                if len(seen) > 50000:
                    raise ValueError("Too many update package members")
                if parts[0] != "app":
                    if len(parts) != 1 or name not in allowed or entry.is_dir():
                        raise ValueError("Update ZIP contains non-application content")
                elif len(parts) > 1 and parts[1] not in {"python", "site"}:
                    raise ValueError("Unknown application runtime subtree")
                if entry.is_dir():
                    directories.add(name)
                else:
                    if len(parts) == 1 and name == "app":
                        raise ValueError("Runtime root must be a directory")
                    if entry.file_size > 1024**3:
                        raise ValueError("Update member exceeds size bound")
                    files[name] = entry
                    total += entry.file_size
                    if total > 3 * 1024**3:
                        raise ValueError("Update package exceeds extracted size bound")
            if not {"GAM.exe", "Launch-GAM.py", "portable-manifest.json"}.issubset(files):
                raise ValueError("Required update launcher or manifest is missing")
            # Reject file/directory aliases, including implicit, case-insensitive parents.
            all_dirs = set(directories)
            for name in (*files, *directories):
                parts = name.split("/")
                all_dirs.update("/".join(parts[:i]) for i in range(1, len(parts)))
            if len({name.casefold() for name in all_dirs}) != len(all_dirs) or (
                    {name.casefold() for name in all_dirs} & {name.casefold() for name in files}):
                raise ValueError("Ambiguous update ZIP paths")
            candidate = stage / "candidate"
            candidate.mkdir()
            for name in sorted(all_dirs, key=lambda path: (path.count("/"), path)):
                (candidate / name).mkdir()
            for name, entry in files.items():
                target = candidate / name
                check_path(target.parent)
                with archive.open(entry) as source, target.open("xb") as output:
                    count = 0
                    while chunk := source.read(1024 * 1024):
                        count += len(chunk)
                        if count > entry.file_size:
                            raise ValueError("Update member exceeds its declared length")
                        output.write(chunk)
                    if count != entry.file_size:
                        raise ValueError("Truncated update member")
                    output.flush()
                    os.fsync(output.fileno())
            after = os.fstat(stream.fileno())
            if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                    after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
                raise ValueError("Update archive changed during extraction")
    verify_payload(candidate, release.runtime_manifest_sha256,
                   expected_edition=release.edition, expected_version=release.version)
    return candidate

def cleanup_verified_stage(payload, release, *, public_key, current, edition, permits, confirmed=False):
    """After successful installation, retire only exact authenticated update bytes."""
    from datetime import timedelta
    from .package_maintenance import _digest
    from .standard_installation import _inventory
    if confirmed is not True or type(release) is not VerifiedRelease:
        raise PermissionError("Confirmed successful signed release required for cleanup")
    # Expiry prevents installation, not disposal of previously authenticated
    # bytes. Recheck the exact signed descriptor, not a caller-modified object.
    actual = verify_release(release.signed_bytes, release.signature, public_key=public_key,
                            current=current, edition=edition, permits=permits,
                            now=release.expires-timedelta(seconds=1))
    if actual != release:
        raise ValueError("Update cleanup descriptor changed")
    payload = check_path(payload, file=True)
    stage = check_path(payload.parent)
    if payload.name != "update.zip" or not re.fullmatch(r"gam-update-[0-9a-f]{32}",stage.name):
        raise ValueError("Expected exact owned update stage")
    candidate=check_path(stage/"candidate")
    metadata=check_path(stage/"release.json",file=True)
    signature=check_path(stage/"release.sig",file=True)
    if ({p.name for p in stage.iterdir()} != {"candidate","update.zip","release.json","release.sig"}
            or metadata.read_bytes()!=release.signed_bytes or signature.read_bytes()!=release.signature
            or payload.stat().st_size!=release.size or _digest(payload)!=release.sha256):
        raise ValueError("Unfamiliar signed stage evidence; retained")
    verify_payload(candidate, release.runtime_manifest_sha256,
                   expected_edition=release.edition, expected_version=release.version)
    files,dirs=_inventory(candidate)
    if {p.name for p in candidate.iterdir()} != {name.split("/")[0] for name in (*files,*dirs)}:
        raise ValueError("Unknown update candidate contents; retained")
    expected_dirs=set()
    with zipfile.ZipFile(payload) as archive:
        entries={entry.filename:entry for entry in archive.infolist() if not entry.is_dir()}
        if set(entries)!=set(files):
            raise ValueError("Update candidate contains unfamiliar files")
        for entry in archive.infolist():
            name=entry.filename.rstrip("/")
            parts=name.split("/")
            if entry.is_dir():
                expected_dirs.add(name)
            expected_dirs.update("/".join(parts[:i]) for i in range(1,len(parts)))
        if dirs!=expected_dirs:
            raise ValueError("Unknown update candidate directory; retained")
        for name,entry in entries.items():
            digest=sha256()
            with archive.open(entry) as stream:
                for block in iter(lambda:stream.read(1024*1024),b""):
                    digest.update(block)
            if digest.hexdigest()!=files[name]:
                raise ValueError("Signed candidate changed; retained")
    if _digest(payload)!=release.sha256:
        raise ValueError("Signed payload changed")
    retired=stage.parent/("gam-update-retired-"+uuid4().hex)
    stage.rename(retired)
    for name,digest in files.items():
        path=retired/"candidate"/name
        if _digest(path)!=digest:
            raise ValueError("Retired update component changed; retained")
        path.unlink()
    for name in sorted(dirs,key=lambda v:(v.count("/"),v),reverse=True):
        check_path(retired/"candidate"/name).rmdir()
    check_path(retired/"candidate").rmdir()
    for name,digest in (("update.zip",release.sha256),
                        ("release.json",sha256(release.signed_bytes).hexdigest()),
                        ("release.sig",sha256(release.signature).hexdigest())):
        path=retired/name
        if _digest(path)!=digest:
            raise ValueError("Retired signed update changed; retained")
        path.unlink()
    retired.rmdir()
