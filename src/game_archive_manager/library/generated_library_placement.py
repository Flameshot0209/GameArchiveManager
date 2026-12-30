"""Opt-in ordinary-library placement pilot using only a generated source.

No existing database is adopted, no import/production edits enabled, and
nothing falls back to the project or host temporary directory.
"""
from hashlib import sha256
import os
from pathlib import Path

from ..core.runtime_owned_directory import RuntimeOwnedDirectory
from ..core.runtime_run import checked_run
from ..core.runtime_workload_gate import optional_workload_admission
from .database import LibraryDatabase
from .digital import DigitalArchive
from .physical import PhysicalCollection

_DEV = {"development_mode": True}
_CONFIRM = {"confirmed": True}
_NAME = "generated-library.sqlite3"
_LIMIT = 16 * 1024 * 1024


class GeneratedLibraryPlacement:
    """Own a single new immutable generated library within a reviewed run."""

    def __init__(self, run, *, development_mode=False, confirmed=False, resource_gate=None):
        if development_mode is not True or confirmed is not True:
            raise PermissionError("Explicit generated library placement required.")
        self.run = checked_run(run)
        if self.run.runtime.config.profile == "performance":
            raise ValueError("Performance profile is not qualified for the generated library workspace.")
        self._resource_gate = self.run.require_workload_gate(resource_gate)
        self.owned = RuntimeOwnedDirectory.create(self.run, "gam-library-workspace-", **_DEV, **_CONFIRM)
        self.path = self.owned.file_path(_NAME)
        self._file_id = None
        self._digest = None
        self._sample_kind = None

    @property
    def resource_gate(self):
        return self._resource_gate

    def admission(self, kind, *, confirmed=True):
        gate = self.run.require_workload_gate(self._resource_gate)
        return optional_workload_admission(self.run.runtime, gate, kind,
                                           development_mode=True, confirmed=confirmed)

    def _fingerprint(self, identity):
        path = self.owned.checked_file(_NAME, identity)
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            if ((before.st_dev, before.st_ino) != identity or before.st_nlink != 1
                    or not 0 < before.st_size <= _LIMIT):
                raise ValueError("Generated library identity or size changed.")
            raw = stream.read(_LIMIT + 1)
            after = os.fstat(stream.fileno())
        if (len(raw) != before.st_size or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
                != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)):
            raise ValueError("Generated library changed while reading.")
        current = self.owned.checked_file(_NAME, identity).stat()
        if (current.st_size, current.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError("Generated library changed after reading.")
        return sha256(raw).hexdigest()

    def require_library(self, path=None):
        if path is not None and Path(path) != self.path:
            raise ValueError("Only this run's original generated library is permitted.")
        if self._file_id is None or self._digest is None:
            raise ValueError("Create the generated sample library explicitly first.")
        if self._fingerprint(self._file_id) != self._digest:
            raise ValueError("Original generated library bytes changed.")
        return self.path

    def create_sample(self, *, confirmed=False, fixture="library"):
        if confirmed is not True:
            raise PermissionError("Explicit generated sample-library creation required.")
        if type(fixture) is not str or fixture not in {"library", "merge_review"}:
            raise ValueError("Unknown generated sample fixture.")
        if self._file_id is not None:
            if fixture != self._sample_kind:
                raise ValueError("Generated sample fixture cannot be changed after creation.")
            return self.require_library()
        with self.admission("indexing", confirmed=confirmed):
            return self._create_sample(fixture)

    def _create_sample(self, fixture):
        path, identity = self.owned.create_file(_NAME)
        # These are newly generated records only. Never adopt an existing
        # file even after a failed initialization.
        library = LibraryDatabase(path)
        library.initialize()
        self.owned.checked_file(_NAME, identity)
        PhysicalCollection(path).initialize()
        self.owned.checked_file(_NAME, identity)
        DigitalArchive(path).initialize()
        def game(title, platform):
            self.owned.checked_file(_NAME, identity)
            return library.create_game(title, platform)

        def version(gid, platform, edition):
            self.owned.checked_file(_NAME, identity)
            return library.add_version(gid, platform, edition)

        if fixture == "library":
            gid = game("Generated Adventure", "PS2")
            version(gid, "Wii", "Generated Special Edition")
            game("Generated Racing", "PS2")
        else:
            # Intentionally equivalent fictitious identities only. Distinct
            # pairs cover separate-console, duplicate and distinct editions.
            for kind in ("Ordinary", "Duplicate", "Distinct"):
                title = f"Generated {kind} Adventure"
                source = game(title, "PS2")
                moving = version(source, "Wii", "Special Edition")
                survivor = game(title, "PS3")
                if kind != "Ordinary":
                    version(survivor, "Wii",
                            "Special Edition" if kind == "Duplicate" else "Collector Edition")
                if kind != "Duplicate":
                    self.owned.checked_file(_NAME, identity)
                    PhysicalCollection(path).set_copies(moving, "Generated Owner", 2)
                    self.owned.checked_file(_NAME, identity)
                    DigitalArchive(path).mark_imported_verified(moving)
            game("Generated Removal Quest", "DS")
            game("Generated Unrelated Quest", "GBA")
        self._sample_kind = fixture
        self._digest = self._fingerprint(identity)
        self._file_id = identity
        return self.require_library()

