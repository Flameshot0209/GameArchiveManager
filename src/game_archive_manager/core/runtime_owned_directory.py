"""Exact process-local generated workspace directory and file ownership.

A validated pathname is not a lease. Check original identities at operation
boundaries; never follow a replaced path or recursively clean unknown contents.
"""
from dataclasses import dataclass
from pathlib import Path
import os
import stat

from .runtime_run import RuntimeFixtureRun, checked_run, _identity
from ..library.persistent_drive_registry import _ordinary_path

_PREFIXES = ("gam-library-workspace-", "gam-artwork-review-", "gam-owner-artwork-store-", "gam-title-editor-sandbox-", "gam-import-review-", "gam-import-execution-", "gam-import-receipt-", "gam-import-recovery-", "gam-library-export-", "gam-import-restore-", "gam-benchmark-work-", "gam-benchmark-report-", "gam-owner-batch-evidence-", "gam-owner-library-receipt-")


@dataclass(frozen=True)
class RuntimeOwnedDirectory:
    run: RuntimeFixtureRun
    path: Path
    prefix: str
    identity: tuple[int, int]

    @classmethod
    def create(cls, run, prefix, *, development_mode=False, confirmed=False):
        if development_mode is not True or confirmed is not True:
            raise PermissionError("Explicit generated workspace allocation required.")
        if prefix not in _PREFIXES:
            raise ValueError("Unknown generated workspace directory role.")
        scope = checked_run(run)
        path = scope.new_directory(prefix)
        owned = cls(scope, path, prefix, _identity(path))
        owned.checked_directory()
        return owned

    def checked_directory(self):
        if self.prefix not in _PREFIXES:
            raise ValueError("Unknown generated workspace directory role.")
        path = checked_run(self.run).require_directory(self.path, self.prefix)
        if _identity(path) != self.identity:
            raise ValueError("Original generated workspace directory changed.")
        return path

    def file_path(self, name):
        if (type(name) is not str or not name or name in (".", "..")
                or Path(name).name != name or "/" in name or "\\" in name
                or ":" in name or name.endswith((" ", "."))):
            raise ValueError("Exact generated workspace filename required.")
        return self.checked_directory() / name

    def checked_file(self, name, identity):
        path = self.file_path(name)
        _ordinary_path(path)
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or (info.st_dev, info.st_ino) != identity
                or info.st_dev != self.identity[0] or info.st_ino <= 0):
            raise ValueError("Original generated workspace file identity changed.")
        return path

    def create_file(self, name):
        path = self.file_path(name)
        # Exclusive empty-file creation prevents adopting an unfamiliar DB.
        with path.open("xb") as stream:
            info = os.fstat(stream.fileno())
            identity = (info.st_dev, info.st_ino)
        return self.checked_file(name, identity), identity

    def remove_single_file(self, name, identity):
        """Only remove an exact original single-file scratch directory.

        Unexpected sidecars, foreign entries, changed identities or I/O errors
        retain evidence; callers report the retained path. No recursive cleanup.
        """
        try:
            directory = self.checked_directory()
            path = self.checked_file(name, identity)
            if tuple(directory.iterdir()) != (path,):
                return False
            self.checked_file(name, identity).unlink()
            self.checked_directory().rmdir()
            return True
        except (OSError, ValueError):
            return False

