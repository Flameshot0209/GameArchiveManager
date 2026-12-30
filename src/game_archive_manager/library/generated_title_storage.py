"""Guarded generated-only title sandbox with exact tracked backup ownership."""
from contextlib import closing
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import stat
from uuid import uuid4

from ..core.runtime_owned_directory import RuntimeOwnedDirectory
from ..core.runtime_run import _identity
from .generated_library_placement import GeneratedLibraryPlacement
from .grid_adapter import LibraryGridAdapter
from .persistent_drive_registry import _ordinary_path
from .pre_import_backup import PreImportBackup

_DEV = {"development_mode": True}
_CONFIRM = {"confirmed": True}
_SNAPSHOT = "disposable_library.sqlite3"
_BASELINE = "initial_library.sqlite3"
_BACKUP = "master_library.pre_edit.sqlite3"
_BASELINE_LIMIT = 16 * 1024 * 1024


class GeneratedTitleStorage:
    """Scoped editor transactions; retain uncertain evidence, never recurse."""

    def __init__(self, placement, *, development_mode=False, confirmed=False):
        if development_mode is not True or confirmed is not True:
            raise PermissionError("Explicit scoped title sandbox creation required.")
        if type(placement) is not GeneratedLibraryPlacement:
            raise ValueError("Exact generated library placement required.")
        with placement.admission("import", confirmed=confirmed):
            self._initialize(placement)

    def _initialize(self, placement):
        self.placement = placement
        self.source = placement.require_library()
        self.owned = RuntimeOwnedDirectory.create(placement.run, "gam-title-editor-sandbox-", **_DEV, **_CONFIRM)
        self.name = str(self.owned.path)
        self.retained_directory = None
        self._closed = False
        self._stage = None
        self._backup_id = None
        self._operation_backups = {}
        self._operation_stage = False
        try:
            self.snapshot, self._snapshot_id = self.owned.create_file(_SNAPSHOT)
            self.baseline, self._baseline_id = self.owned.create_file(_BASELINE)
            self.backups = self.owned.file_path("backups")
            self.backups.mkdir()
            self._backups_id = _identity(self.backups)
            self._copy(self.source, self.snapshot)
            self.placement.require_library()
            self.owned.checked_file(_SNAPSHOT, self._snapshot_id)
            self._copy(self.snapshot, self.baseline)
            for p in (self.snapshot, self.baseline):
                PreImportBackup._validate(p)
                LibraryGridAdapter(p).load()
            self._baseline_digest = self._baseline_fingerprint()
            self.checked_target(self.snapshot, self.backups)
        except BaseException:
            # An interrupted initialization is not proof that every path still
            # belongs to us. Preserve the bounded generated directory.
            self.retained_directory = self.owned.path
            print(f"Retained incomplete scoped title sandbox: {self.retained_directory}", flush=True)
            raise

    @staticmethod
    def _copy(source, target):
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=10)) as original:
            original.execute("PRAGMA query_only=ON")
            with closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True, timeout=10)) as copied:
                original.backup(copied)

    def _checked_backups(self):
        directory = self.owned.file_path("backups")
        if directory != self.backups or _identity(directory) != self._backups_id:
            raise ValueError("Original scoped editor backup directory changed.")
        return directory

    def _checked_backup_file(self, path, identity):
        if path.parent != self._checked_backups():
            raise ValueError("Scoped editor backup escaped its original directory.")
        _ordinary_path(path)
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or (info.st_dev, info.st_ino) != identity or info.st_dev != self.owned.identity[0]):
            raise ValueError("Original scoped editor backup file identity changed.")
        return path

    def _check_backup_entries(self):
        directory = self._checked_backups()
        expected = set()
        if self._backup_id is not None:
            expected.add(self._checked_backup_file(directory / _BACKUP, self._backup_id))
        for path, (identity, _) in self._operation_backups.items():
            expected.add(self._checked_backup_file(path, identity))
        if self._stage is not None:
            expected.add(self._checked_backup_file(*self._stage))
        if set(directory.iterdir()) != expected:
            raise ValueError("Unfamiliar scoped editor backup evidence; no write or cleanup authorized.")
        return directory

    def _baseline_fingerprint(self):
        path = self.owned.checked_file(_BASELINE, self._baseline_id)
        return self._fingerprint(path, self._baseline_id, "baseline",
                                 lambda: self.owned.checked_file(_BASELINE, self._baseline_id))

    @staticmethod
    def _fingerprint(path, identity, label, recheck):
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            if ((before.st_dev, before.st_ino) != identity or before.st_nlink != 1
                    or not 0 < before.st_size <= _BASELINE_LIMIT):
                raise ValueError(f"Original scoped editor {label} identity or size changed.")
            raw = stream.read(_BASELINE_LIMIT + 1)
            after = os.fstat(stream.fileno())
        if (len(raw) != before.st_size or (before.st_size, before.st_mtime_ns) !=
                (after.st_size, after.st_mtime_ns)):
            raise ValueError(f"Original scoped editor {label} changed while reading.")
        current = recheck().stat()
        if (current.st_size, current.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError(f"Original scoped editor {label} changed after reading.")
        return sha256(raw).digest()

    def checked_target(self, database_path, backup_directory):
        if self._closed:
            raise ValueError("Scoped title sandbox is closed.")
        if Path(database_path) != self.snapshot or Path(backup_directory) != self.backups:
            raise ValueError("Exact original scoped title snapshot and backup directory required.")
        self.placement.require_library()
        target = self.owned.checked_file(_SNAPSHOT, self._snapshot_id)
        if self._baseline_fingerprint() != self._baseline_digest:
            raise ValueError("Original scoped editor baseline bytes changed.")
        self._checked_backups()
        return target

    def create_backup_stage(self, backup):
        self.checked_target(self.snapshot, self.backups)
        directory = self._check_backup_entries()
        if Path(backup) != directory / _BACKUP or self._stage is not None:
            raise ValueError("Exact single scoped editor backup operation required.")
        stage = directory / f".editor_{uuid4().hex}.pending"
        with stage.open("xb") as stream:
            info = os.fstat(stream.fileno())
        self._stage = (stage, (info.st_dev, info.st_ino))
        self._operation_stage = False
        self._check_backup_entries()
        return stage

    def checked_stage(self, stage):
        self.checked_target(self.snapshot, self.backups)
        self._check_backup_entries()
        if self._stage is None or self._stage[0] != stage:
            raise ValueError("Exact owned scoped editor backup stage required.")
        return self._checked_backup_file(*self._stage)

    def publish_backup(self, stage, backup):
        self.checked_stage(stage)
        directory = self._check_backup_entries()
        if self._stage is None or self._stage[0] != stage or self._operation_stage or backup != directory / _BACKUP:
            raise ValueError("Exact reviewed scoped editor backup stage required.")
        identity = self._stage[1]
        os.replace(stage, backup)
        self._stage = None
        self._backup_id = identity
        self._check_backup_entries()

    def checked_advanced_target(self, database_path, backup_directory):
        target = self.checked_target(database_path, backup_directory)
        self._check_backup_entries()
        if self._stage is not None:
            raise ValueError("An unfinished scoped editor backup must be retained.")
        for path, (identity, digest) in self._operation_backups.items():
            if self._operation_fingerprint(path, identity) != digest:
                raise ValueError("Original scoped operation backup bytes changed.")
        return target

    def create_operation_backup(self, operation):
        """Exclusive unique filename; not eligible as evidence until finalized.

        No rename-overwrite or hardlink assumption (portable filesystems vary).
        A crash before finalization leaves unadopted evidence, never a usable
        backup. Only this live storage instance can finalize it.
        """
        self.checked_advanced_target(self.snapshot, self.backups)
        if operation not in {"transfer", "deletion", "recovery", "merge"}:
            raise ValueError("Unknown scoped editor backup operation.")
        path = self.backups / f"master_library.pre_{operation}.{uuid4().hex}.sqlite3"
        with path.open("xb") as stream:
            info = os.fstat(stream.fileno())
        self._stage = (path, (info.st_dev, info.st_ino))
        self._operation_stage = True
        return self.checked_stage(path)

    def _operation_fingerprint(self, path, identity):
        return self._fingerprint(path, identity, "operation backup",
                                 lambda: self._checked_backup_file(path, identity))

    def operation_stage_fingerprint(self, path):
        self.checked_stage(path)
        if not self._operation_stage:
            raise ValueError("An exclusive scoped operation backup is required.")
        identity = self._stage[1]
        return self._operation_fingerprint(path, identity)

    def finalize_operation_backup(self, path, expected_digest):
        digest = self.operation_stage_fingerprint(path)
        if digest != expected_digest:
            raise ValueError("Scoped operation backup changed since validation.")
        identity = self._stage[1]
        self.checked_stage(path)
        self._operation_backups[path] = (identity, digest)
        self._stage = None
        self._operation_stage = False
        return self.checked_operation_backup(path)

    def checked_operation_backup(self, path):
        self.checked_target(self.snapshot, self.backups)
        self._check_backup_entries()
        path = Path(path)
        if path not in self._operation_backups:
            raise ValueError("Original scoped operation backup is not tracked.")
        identity, digest = self._operation_backups[path]
        if self._operation_fingerprint(path, identity) != digest:
            raise ValueError("Original scoped operation backup bytes changed.")
        return path

    def discard_stage(self, stage):
        # Refuse unsafe cleanup rather than guessing at uncertain ownership.
        if self._stage is None or self._stage[0] != stage:
            return
        try:
            self.checked_target(self.snapshot, self.backups)
            self._check_backup_entries()
            path = self._checked_backup_file(*self._stage)
            path.unlink()
            self._stage = None
            self._operation_stage = False
        except (OSError, ValueError):
            self.retained_directory = self.owned.path

    def cleanup(self):
        if self._closed:
            return
        try:
            self.checked_target(self.snapshot, self.backups)
            directory = self._check_backup_entries()
            root = self.owned.checked_directory()
            if self._stage is not None or set(root.iterdir()) != {self.snapshot, self.baseline, directory}:
                raise ValueError("Unfamiliar or pending scoped title evidence.")
            # Validate every completed operation backup before any cleanup.
            for path in self._operation_backups:
                self.checked_operation_backup(path)
            for path, (identity, _) in tuple(self._operation_backups.items()):
                self._check_backup_entries()
                self._checked_backup_file(path, identity).unlink()
                del self._operation_backups[path]
            if self._backup_id is not None:
                self._checked_backup_file(directory / _BACKUP, self._backup_id).unlink()
            self._checked_backups().rmdir()
            self.owned.checked_file(_BASELINE, self._baseline_id).unlink()
            self.owned.checked_file(_SNAPSHOT, self._snapshot_id).unlink()
            self.owned.checked_directory().rmdir()
        except (ValueError, OSError):
            self.retained_directory = self.owned.path
        finally:
            self._closed = True

