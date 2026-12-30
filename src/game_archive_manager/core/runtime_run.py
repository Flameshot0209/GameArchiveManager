"""Explicit generated fixture-run admission and restart receipt.

The receipt must be retained independently of any download locator. It binds
an absolute path and directory identity on this host; it is not migration
authority, a filesystem lease, or permission to use production data.
"""
from dataclasses import dataclass
from hashlib import sha256
import json
import os
import re
from pathlib import Path
from tempfile import mkdtemp

from .runtime_root import RuntimeConfig, RuntimeRoot, _directory, _read_marker
from .runtime_workload_gate import RuntimeWorkloadGate, optional_workload_admission

_PREFIXES = ("gam-manual-review-demo-", "gam-decision-fixture-", "gam-native-browser-fixture-",
             "gam-library-workspace-", "gam-artwork-review-", "gam-owner-artwork-store-", "gam-title-editor-sandbox-", "gam-import-review-", "gam-import-execution-", "gam-import-receipt-", "gam-import-recovery-", "gam-library-export-", "gam-import-restore-", "gam-benchmark-work-", "gam-benchmark-report-", "gam-owner-batch-evidence-", "gam-owner-library-receipt-")
_NESTED = ("gam-reservation-fixture-", "gam-job-fixture-")
_LIMIT = 8192
_BINDING = '.gam-workload-binding.json'
_DIGEST = re.compile(r'[0-9a-f]{64}\Z')


def _identity(path):
    info = _directory(path)
    return (info.st_dev, info.st_ino)


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


@dataclass(frozen=True)
class RuntimeFixtureRun:
    runtime: RuntimeRoot
    directory: Path
    identity: tuple[int, int]
    workload_sha256: str | None = None
    binding_id: tuple[int, int] | None = None

    @classmethod
    def create(cls, runtime, *, development_mode=False, confirmed=False, resource_gate=None):
        if development_mode is not True or confirmed is not True:
            raise PermissionError("Explicit generated fixture run creation required.")
        if type(runtime) is not RuntimeRoot:
            raise ValueError("Exact checked runtime required.")
        digest = None
        if resource_gate is not None:
            if type(resource_gate) is not RuntimeWorkloadGate:
                raise ValueError("Exact generated workload gate required.")
            resource_gate.require_runtime(runtime)
            digest = sha256(resource_gate.receipt().encode("ascii")).hexdigest()
        path = runtime.create_fixture_run(confirmed=True)
        identity = _identity(path)
        binding_id = None
        if digest is not None:
            raw = cls._binding_bytes(runtime, path, identity, digest)
            with (path / _BINDING).open("xb") as stream:
                info = os.fstat(stream.fileno())
                binding_id = (info.st_dev, info.st_ino)
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
        run = cls(runtime, path, identity, digest, binding_id)
        run.checked_directory()
        run.require_workload_gate(resource_gate)
        return run

    @staticmethod
    def _binding_bytes(runtime, path, identity, digest):
        return _encode({"version": 1, "runtime_id": runtime.runtime_id,
                        "run": path.name, "identity": list(identity),
                        "workload_sha256": digest}).encode("ascii")

    def require_workload_gate(self, resource_gate):
        """Bind participating operations to independently retained gate evidence."""
        self.checked_directory()
        if resource_gate is None:
            if self.workload_sha256 is not None:
                raise ValueError("This generated run requires its independent workload gate receipt.")
            return None
        if type(resource_gate) is not RuntimeWorkloadGate:
            raise ValueError("Exact generated workload gate required.")
        resource_gate.require_runtime(self.runtime)
        digest = sha256(resource_gate.receipt().encode("ascii")).hexdigest()
        if self.workload_sha256 is not None and digest != self.workload_sha256:
            raise ValueError("Workload receipt differs from the exact original run binding.")
        return resource_gate

    def open_workload_gate(self, receipt):
        """Open an explicitly supplied gate, never discover/adopt one from disk."""
        self.checked_directory()
        if receipt is None:
            return self.require_workload_gate(None)
        if self.workload_sha256 is None:
            raise ValueError("Legacy generated runtime receipt has no workload binding.")
        # Canonical bytes and their digest are independently checked.
        if (type(receipt) is not str or not 0 < len(receipt) <= _LIMIT
                or sha256(receipt.encode("utf-8")).hexdigest() != self.workload_sha256):
            raise ValueError("Workload receipt differs from the exact original run binding.")
        gate = RuntimeWorkloadGate.open(self.runtime, receipt, development_mode=True, confirmed=True)
        return self.require_workload_gate(gate)

    def checked_directory(self):
        if type(self.runtime) is not RuntimeRoot:
            raise ValueError("Exact checked runtime required.")
        parent = self.runtime.checked_path("work")
        if (not isinstance(self.directory, Path) or self.directory.parent != parent
                or not self.directory.name.startswith("gam-runtime-run-")
                or _identity(self.directory) != self.identity
                or self.identity[0] != _identity(parent)[0]):
            raise ValueError("Original generated runtime run identity changed.")
        marker = self.directory / _BINDING
        if self.workload_sha256 is None:
            if self.binding_id is not None:
                raise ValueError("Invalid legacy generated run binding.")
            try:
                marker.lstat()
            except FileNotFoundError:
                pass
            else:
                raise ValueError("Legacy receipt cannot open a workload-bound generated run.")
        else:
            if (type(self.workload_sha256) is not str or not _DIGEST.fullmatch(self.workload_sha256)
                    or type(self.binding_id) is not tuple or len(self.binding_id) != 2
                    or any(type(i) is not int or i < 0 for i in self.binding_id)
                    or not self.binding_id[1] or self.binding_id[0] != self.identity[0]):
                raise ValueError("Invalid generated workload binding.")
            expected = self._binding_bytes(self.runtime, self.directory, self.identity, self.workload_sha256)
            if _read_marker(marker) != (expected, self.binding_id):
                raise ValueError("Original generated workload binding identity or bytes changed.")
        return self.directory

    def require_directory(self, path, prefix, *, parent=None):
        root = self.checked_directory()
        if parent is None:
            parent = root
            allowed = _PREFIXES
        else:
            self.require_directory(parent, "gam-manual-review-demo-")
            allowed = _NESTED
        if (prefix not in allowed or not isinstance(path, Path)
                or path.parent != parent or not path.name.startswith(prefix)
                or _identity(path)[0] != self.identity[0]):
            raise ValueError("Directory is outside the exact generated runtime run.")
        return path

    def new_directory(self, prefix):
        if prefix not in _PREFIXES:
            raise ValueError("Unknown generated runtime fixture directory.")
        path = Path(mkdtemp(prefix=prefix, dir=self.checked_directory()))
        return self.require_directory(path, prefix)

    def receipt(self):
        directory = self.checked_directory()
        config = self.runtime.config
        value = {"version": 1, "root": str(self.runtime.root),
                 "runtime_id": self.runtime.runtime_id, "mode": config.mode,
                 "profile": config.profile, "run": directory.name,
                 "identity": list(self.identity)}
        if self.workload_sha256 is not None:
            value.update(version=2, workload_sha256=self.workload_sha256,
                         binding_id=list(self.binding_id))
        return _encode(value)

    def digest(self):
        return sha256(self.receipt().encode("utf-8")).hexdigest()

    @classmethod
    def reopen(cls, receipt, *, development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit generated runtime receipt required.")
        if type(receipt) is not str or not 0 < len(receipt) <= _LIMIT:
            raise ValueError("Exact bounded independent runtime receipt required.")
        try:
            value = json.loads(receipt)
            base = {"version", "root", "runtime_id", "mode", "profile", "run", "identity"}
            if type(value) is not dict or type(value.get("version")) is not int:
                raise ValueError("Invalid independent generated runtime receipt.")
            version = value["version"]
            if (version not in (1, 2)
                    or set(value) != (base if version == 1 else base | {"workload_sha256", "binding_id"})
                    or type(value["root"]) is not str or type(value["run"]) is not str
                    or Path(value["run"]).name != value["run"]
                    or not value["run"].startswith("gam-runtime-run-")
                    or type(value["identity"]) is not list or len(value["identity"]) != 2
                    or any(type(i) is not int or i < 0 for i in value["identity"])
                    or not value["identity"][1] or receipt != _encode(value)):
                raise ValueError("Invalid independent generated runtime receipt.")
            digest = value.get("workload_sha256")
            binding_id = value.get("binding_id")
            if version == 2 and (type(digest) is not str or not _DIGEST.fullmatch(digest)
                    or type(binding_id) is not list or len(binding_id) != 2
                    or any(type(i) is not int or i < 0 for i in binding_id) or not binding_id[1]):
                raise ValueError("Invalid generated workload binding receipt.")
            runtime = RuntimeRoot.open(Path(value["root"]), value["runtime_id"],
                RuntimeConfig(value["mode"], value["profile"]), development_mode=True)
            run = cls(runtime, runtime.checked_path("work") / value["run"], tuple(value["identity"]),
                      digest, None if binding_id is None else tuple(binding_id))
            if run.receipt() != receipt:
                raise ValueError("Original generated runtime receipt changed.")
            return run
        except (TypeError, KeyError, AttributeError, RecursionError) as exc:
            raise ValueError("Invalid independent generated runtime receipt.") from exc


def checked_run(run):
    if type(run) is not RuntimeFixtureRun:
        raise ValueError("Exact generated runtime fixture run required.")
    run.checked_directory()
    return run


def recovery_workload_gate(runtime_run, receipt):
    """Validate the independently supplied recovery receipt before any operation."""
    if runtime_run is None:
        if receipt is not None:
            raise ValueError("A workload receipt requires its exact runtime run receipt.")
        return None
    return checked_run(runtime_run).open_workload_gate(receipt)


def recovery_workload_admission(runtime_run, resource_gate, *, development_mode=False):
    """Hold recovery capacity throughout the actual child/service operation."""
    if development_mode is not True:
        raise PermissionError("Explicit generated recovery admission required.")
    if runtime_run is None:
        if resource_gate is not None:
            raise ValueError("A workload gate requires its exact runtime run.")
        return optional_workload_admission(None, None, "recovery")
    run = checked_run(runtime_run)
    gate = run.require_workload_gate(resource_gate)
    return optional_workload_admission(run.runtime, gate, "recovery", development_mode=True, confirmed=True)

