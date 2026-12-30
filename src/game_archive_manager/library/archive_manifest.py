"""Bounded ZIP member planning and exact multi-file directory verification."""
from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import stat

_MAX_ENTRIES = 2048


def _safe_relative(value):
    from .pipeline_archive import _safe_name
    if not isinstance(value, str) or len(value) > 240:
        return False
    return all(_safe_name(part) for part in value.split("/"))


@dataclass(frozen=True)
class MemberPlan:
    files: tuple
    directories: tuple[str, ...]
    total_bytes: int

    @property
    def single_root_file(self):
        return len(self.files) == 1 and not self.directories


def plan_members(archive, maximum):
    entries = archive.infolist()
    if not 0 < len(entries) <= _MAX_ENTRIES:
        raise ValueError("ZIP member count exceeds the configured bound")
    explicit = set()
    names = {}
    types = {}
    files = []
    total = 0

    def add(name, kind):
        key = name.casefold()
        if key in names and names[key] != name:
            raise ValueError("ZIP contains case-insensitive path collisions")
        if key in types and types[key] != kind:
            raise ValueError("ZIP path is both a file and a directory")
        names[key], types[key] = name, kind

    for item in entries:
        directory = item.is_dir()
        name = item.filename[:-1] if directory else item.filename
        mode = stat.S_IFMT(item.external_attr >> 16)
        if (item.orig_filename != item.filename or not _safe_relative(name)
                or item.flag_bits & 1 or name in explicit
                or mode not in ((0, stat.S_IFDIR) if directory else (0, stat.S_IFREG))
                or (not directory and item.external_attr & 0x10)
                or item.file_size < 0 or (directory and item.file_size != 0)):
            raise ValueError("Unsafe, duplicate or unsupported ZIP member")
        explicit.add(name)
        parts = name.split("/")
        for length in range(1, len(parts)):
            add("/".join(parts[:length]), "directory")
        add(name, "directory" if directory else "file")
        if not directory:
            total += item.file_size
            if total > maximum:
                raise ValueError("ZIP expanded size exceeds authorized bound")
            files.append((name, item))
    if not files or total <= 0 or len(names) > _MAX_ENTRIES:
        raise ValueError("ZIP contains no payload or too many expanded paths")
    directories = tuple(sorted(names[key] for key in names if types[key] == "directory"))
    return MemberPlan(tuple(sorted(files, key=lambda pair: pair[0])), directories, total)


def canonical_manifest(directories, members):
    return json.dumps({"directories": directories, "members": members},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _manifest(directories, members):
    directories = list(directories)
    members = list(members)
    return {"kind": "manifest", "directories": directories, "members": members,
            "size": sum(row["size"] for row in members),
            "sha256": sha256(canonical_manifest(directories, members).encode("ascii")).hexdigest()}


def _inventory(root):
    from .pipeline_archive import _check_path
    root = _check_path(root)
    if not root.is_dir():
        raise ValueError("Expected an owned payload directory")
    directories, files = set(), set()
    def on_error(exc):
        raise exc
    for parent, dirs, paths in os.walk(root, followlinks=False, onerror=on_error):
        for name in dirs:
            child = _check_path(Path(parent) / name)
            if not child.is_dir():
                raise ValueError("Unexpected linked or non-directory child")
            directories.add(child.relative_to(root).as_posix())
        for name in paths:
            child = _check_path(Path(parent) / name, file=True)
            files.add(child.relative_to(root).as_posix())
        if len(directories) + len(files) > _MAX_ENTRIES:
            raise ValueError("Payload directory exceeds expected member count")
    return directories, files


def validate_manifest(evidence):
    if (type(evidence) is not dict or set(evidence) !=
            {"kind", "directories", "members", "size", "sha256"}
            or evidence["kind"] != "manifest"):
        raise ValueError("Unsupported directory manifest")
    directories, members = evidence["directories"], evidence["members"]
    if (type(directories) is not list or type(members) is not list
            or not 0 < len(members) <= _MAX_ENTRIES
            or len(directories) + len(members) > _MAX_ENTRIES
            or not all(_safe_relative(name) for name in directories)):
        raise ValueError("Invalid manifest directory structure")
    paths = []
    for row in members:
        if (type(row) is not dict or set(row) != {"path", "size", "sha256"}
                or not _safe_relative(row["path"]) or type(row["size"]) is not int
                or row["size"] < 0 or not isinstance(row["sha256"], str)
                or len(row["sha256"]) != 64
                or any(ch not in "0123456789abcdef" for ch in row["sha256"])):
            raise ValueError("Invalid file manifest evidence")
        paths.append(row["path"])
    combined = directories + paths
    if (directories != sorted(directories) or paths != sorted(paths)
            or len({name.casefold() for name in combined}) != len(combined)
            or evidence != _manifest(directories, members) or evidence["size"] <= 0):
        raise ValueError("Manifest digest or path set differs")
    return directories, members


def verify_manifest(root, evidence):
    from .pipeline_archive import _verify
    directories,members=validate_manifest(evidence)
    paths=[row["path"] for row in members]
    root = Path(root)
    actual_dirs, actual_files = _inventory(root)
    if actual_dirs != set(directories) or actual_files != set(paths):
        raise ValueError("Payload directory differs from its exact member manifest")
    for row in members:
        path = root.joinpath(*row["path"].split("/"))
        _verify(path, {"size": row["size"], "sha256": row["sha256"]}, allow_empty=True)
    return True


def _clear_owned_partial(root, directories, files):
    from .pipeline_archive import _check_path, _remove
    if not root.exists() and not root.is_symlink():
        return
    actual_dirs, actual_files = _inventory(root)
    if not actual_dirs.issubset(set(directories)) or not actual_files.issubset(set(files)):
        raise ValueError("Unexpected contents in interrupted extraction; preserve for review")
    for name in actual_files:
        _remove(root.joinpath(*name.split("/")))
    for name in sorted(actual_dirs, key=lambda item: (item.count("/"), item), reverse=True):
        _check_path(root.joinpath(*name.split("/"))).rmdir()
    _check_path(root).rmdir()


def extract_manifest(archive, plan, partial, progress=None, *, writer=None):
    from .pipeline_archive import _stream
    _clear_owned_partial(partial, plan.directories, [name for name, _ in plan.files])
    partial.mkdir()
    for name in sorted(plan.directories, key=lambda item: (item.count("/"), item)):
        partial.joinpath(*name.split("/")).mkdir()
    members, done = [], 0
    for name, info in plan.files:
        with archive.open(info) as source:
            callback = None if progress is None else lambda size, total: progress(done + size, plan.total_bytes)
            evidence = _stream(source, partial.joinpath(*name.split("/")), info.file_size,
                               total=info.file_size, progress=callback, allow_empty=True, writer=writer)
        members.append({"path": name, **evidence})
        done += evidence["size"]
    evidence = _manifest(plan.directories, members)
    verify_manifest(partial, evidence)
    return evidence


def promote_manifest(partial, final, evidence):
    if final.exists() or final.is_symlink():
        verify_manifest(final, evidence)
        if partial.exists() or partial.is_symlink():
            verify_manifest(partial, evidence)
            _clear_owned_partial(partial, evidence["directories"], [row["path"] for row in evidence["members"]])
        return
    verify_manifest(partial, evidence)
    partial.rename(final)
    verify_manifest(final, evidence)
