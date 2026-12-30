"""Application-owned persistent state layout, independent of drive and CWD.

Portable roots are relative to the actual launcher location, not the original
installer, a registry entry, or AppData. An existing state directory must have
the expected marker; this does not adopt or migrate legacy runtime receipts.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

_NAME = "GAM-data"
_MARKER = "layout.json"
_SUBDIRS = ("library", "artwork", "queues", "staging", "logs")
_ID = re.compile(r"[0-9a-f]{32}")


def _checked(path):
    path = Path(path).absolute()
    for node in (path, *path.parents):
        try:
            info = node.lstat()
        except FileNotFoundError:
            continue
        if (stat.S_ISLNK(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise ValueError("Application data cannot traverse linked directories")
    return path


@dataclass(frozen=True)
class ApplicationLayout:
    root: Path
    mode: str
    layout_id: str

    @classmethod
    def portable(cls, launcher_directory, *, create=False):
        directory = _checked(launcher_directory)
        if not directory.is_dir():
            raise ValueError("Portable launcher directory must exist")
        return cls._open(directory / _NAME, "portable", create=create)

    @classmethod
    def standard(cls, application_data_directory, *, create=False):
        directory = _checked(application_data_directory)
        if not directory.is_dir():
            raise ValueError("Explicit per-user application data parent must exist")
        return cls._open(directory / _NAME, "standard", create=create)

    @classmethod
    def _open(cls, root, mode, *, create):
        root = _checked(root)
        if not root.exists():
            if not create:
                raise FileNotFoundError("Application state has not been initialized")
            root.mkdir()
            layout_id = uuid4().hex
            for name in _SUBDIRS:
                (root / name).mkdir()
            with (root / _MARKER).open("x", encoding="utf-8") as stream:
                json.dump({"format": 1, "mode": mode, "layout_id": layout_id}, stream)
                stream.flush()
                os.fsync(stream.fileno())
        marker = _checked(root / _MARKER)
        if (not marker.is_file() or marker.stat().st_size > 4096
                or marker.stat().st_nlink != 1):
            raise ValueError("State directory lacks a valid application marker")
        data = json.loads(marker.read_text(encoding="utf-8"))
        if (not isinstance(data, dict) or set(data) != {"format", "mode", "layout_id"}
                or data["format"] != 1 or data["mode"] != mode
                or not isinstance(data["layout_id"], str) or not _ID.fullmatch(data["layout_id"])):
            raise ValueError("State layout marker is not supported")
        for name in _SUBDIRS:
            if not _checked(root / name).is_dir():
                raise ValueError(f"Missing application state directory: {name}")
        return cls(root, mode, data["layout_id"])

    def directory(self, name):
        if name not in _SUBDIRS:
            raise ValueError("Unrecognized application state directory")
        path = _checked(self.root / name)
        if not path.is_dir():
            raise ValueError("Application state directory is missing")
        return path

    def queue_database(self):
        return _checked(self.directory("queues") / "acquisition.sqlite3")

    def library_database(self):
        return _checked(self.directory("library") / "master.sqlite3")

    def artwork_directory(self):
        return self.directory("artwork")
