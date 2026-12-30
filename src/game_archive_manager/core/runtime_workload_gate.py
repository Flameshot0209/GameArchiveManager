"""Generated-only per-runtime cooperative workload admission.

Provisional policy, not measured RAM/CPU limits or a machine-wide scheduler.
A lease constrains participating operation lifetimes only; it neither proves
quiescence nor reconciles durable jobs, storage reservations or import receipts.
The caller must retain its lease until all work (including delegated work) stops.
"""
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass
import errno
import json
import os
from pathlib import Path
import re
import stat
from threading import get_ident
from uuid import uuid4

from .runtime_root import RuntimeRoot, _directory, _encode, _read_marker

_GATE_DIRECTORY = "gam-workload-admission"
_DESCRIPTOR = "gate.json"
_LIMIT = 8192
# Fixed beyond every bounded buffered receipt read (Windows mandatory range
# locks can reject reads overlapping even a lock byte past end of file).
_LOCK_OFFSET = 64 * 1024 * 1024
_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
_SCHEMA = 1
# Policy is intentionally conservative and provisional until measured.
# Each operation needs one task slot and its weight in resource slots.
_LIMITS = {"conservative": (1, 2), "balanced": (2, 3), "performance": (4, 6)}
_WEIGHTS = {
    "download": 1, "transfer": 1, "verification": 1, "indexing": 1,
    "export": 1, "extraction": 2, "import": 2, "recovery": 2,
}


class WorkloadBusyError(RuntimeError):
    """A cooperating operation holds the admission mutex or required capacity."""


class WorkloadGateUnavailable(RuntimeError):
    """Admission evidence or OS locking is unavailable; do not start work."""


@dataclass(frozen=True)
class WorkloadPolicy:
    profile: str
    max_tasks: int
    resource_units: int


def workload_policy(profile):
    if type(profile) is not str or profile not in _LIMITS:
        raise ValueError("Explicit known generated resource profile required.")
    tasks, units = _LIMITS[profile]
    return WorkloadPolicy(profile, tasks, units)


def workload_weight(kind):
    if type(kind) is not str or kind not in _WEIGHTS:
        raise ValueError("Explicit known generated workload kind required.")
    return _WEIGHTS[kind]


def _require(runtime, development_mode, confirmed):
    if development_mode is not True or confirmed is not True:
        raise PermissionError("Explicit generated workload admission required.")
    if type(runtime) is not RuntimeRoot:
        raise ValueError("Exact generated runtime required.")


def _id(info):
    return info.st_dev, info.st_ino


def _parse_id(value):
    if (type(value) is not list or len(value) != 2
            or any(type(x) is not int or x < 0 for x in value) or not value[1]):
        raise ValueError("Invalid workload lock or directory identity.")
    return tuple(value)


def _names(policy):
    return ("admission.lock", *(f"task-{i}.lock" for i in range(policy.max_tasks)),
            *(f"unit-{i}.lock" for i in range(policy.resource_units)))


def _lock_record(gate_id, runtime_id, name):
    return _encode({"schema": _SCHEMA, "gate_id": gate_id, "runtime_id": runtime_id, "role": name})


def _create_file(path, raw):
    with path.open("xb") as handle:
        info = os.fstat(handle.fileno())
        identity = _id(info)
        handle.write(raw)
        handle.flush()
        os.fsync(handle.fileno())
    if _read_marker(path) != (raw, identity):
        raise WorkloadGateUnavailable("Generated workload lock publication changed.")
    return identity


def _decode_receipt(receipt):
    if type(receipt) is not str or not 0 < len(receipt) <= _LIMIT:
        raise ValueError("Exact bounded independent workload gate receipt required.")
    try:
        raw = receipt.encode("ascii")
        value = json.loads(raw)
    except (UnicodeError, ValueError, RecursionError) as exc:
        raise ValueError("Invalid workload gate receipt.") from exc
    if (type(value) is not dict or _encode(value) != raw
            or set(value) != {"schema", "gate_id", "runtime_id", "root", "mode", "profile",
                              "directory_id", "descriptor_id", "locks", "policy"}
            or type(value["schema"]) is not int or value["schema"] != _SCHEMA
            or type(value["gate_id"]) is not str or not _ID_RE.fullmatch(value["gate_id"])):
        raise ValueError("Unsupported or noncanonical workload gate receipt.")
    return raw, value


def _nonblocking_lock(handle):
    """Acquire a cooperating OS lock; the sole release is closing its handle."""
    try:
        if os.name == "nt":
            import msvcrt
            if _LIMIT + 1 >= _LOCK_OFFSET:
                raise WorkloadGateUnavailable("Workload lock offset overlaps receipt read bound.")
            handle.seek(_LOCK_OFFSET)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            handle.seek(0)
        elif os.name == "posix":
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            raise WorkloadGateUnavailable("No supported cooperating workload lock implementation.")
    except ImportError as exc:
        raise WorkloadGateUnavailable("OS workload locking unavailable.") from exc
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK) or getattr(exc, "winerror", None) in (32, 33):
            raise WorkloadBusyError("Cooperating workload lock busy or inaccessible.") from exc
        raise WorkloadGateUnavailable("OS workload locking unavailable; do not start work.") from exc


class RuntimeWorkloadGate:
    """One deterministic generated lock set per exact retained runtime receipt."""

    def __init__(self):
        raise TypeError("Use explicit create or open with the independent receipt.")

    @classmethod
    def create(cls, runtime, *, development_mode=False, confirmed=False):
        _require(runtime, development_mode, confirmed)
        config = runtime.config
        policy = workload_policy(config.profile)
        directory = runtime.checked_path("logs") / _GATE_DIRECTORY
        # Refuse existing or partially created gate rather than adopting or
        # resetting locks another process may still hold.
        directory.mkdir()
        directory_id = _id(_directory(directory))
        gate_id = uuid4().hex
        identities = {}
        for name in _names(policy):
            if _id(_directory(directory)) != directory_id:
                raise WorkloadGateUnavailable("Generated workload directory replaced during creation.")
            identities[name] = _create_file(directory / name, _lock_record(gate_id, runtime.runtime_id, name))
        descriptor = directory / _DESCRIPTOR
        with descriptor.open("xb") as handle:
            descriptor_id = _id(os.fstat(handle.fileno()))
            value = {
                "schema": _SCHEMA, "gate_id": gate_id, "runtime_id": runtime.runtime_id,
                "root": str(runtime.root), "mode": config.mode, "profile": config.profile,
                "directory_id": list(directory_id), "descriptor_id": list(descriptor_id),
                "locks": {name: list(identity) for name, identity in identities.items()},
                "policy": {"max_tasks": policy.max_tasks, "resource_units": policy.resource_units},
            }
            raw = _encode(value)
            if len(raw) > _LIMIT:
                raise WorkloadGateUnavailable("Generated workload descriptor exceeds bounds.")
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        # Independent receipt must be retained by the caller; a pathname
        # alone is not authorization to reopen a partial or replaced gate.
        return cls.open(runtime, raw.decode("ascii"), development_mode=True, confirmed=True)

    @classmethod
    def open(cls, runtime, receipt, *, development_mode=False, confirmed=False):
        _require(runtime, development_mode, confirmed)
        raw, value = _decode_receipt(receipt)
        config = runtime.config
        policy = workload_policy(config.profile)
        if (value["root"] != str(runtime.root) or value["runtime_id"] != runtime.runtime_id
                or value["mode"] != config.mode or value["profile"] != config.profile
                or type(value["policy"]) is not dict
                or set(value["policy"]) != {"max_tasks", "resource_units"}
                or type(value["policy"]["max_tasks"]) is not int
                or type(value["policy"]["resource_units"]) is not int
                or value["policy"] != {"max_tasks": policy.max_tasks, "resource_units": policy.resource_units}
                or type(value["locks"]) is not dict or set(value["locks"]) != set(_names(policy))):
            raise ValueError("Workload gate receipt differs from exact runtime and policy.")
        directory_id = _parse_id(value["directory_id"])
        descriptor_id = _parse_id(value["descriptor_id"])
        locks = {name: _parse_id(identity) for name, identity in value["locks"].items()}
        all_ids = (directory_id, descriptor_id, *locks.values())
        if len(set(all_ids)) != len(all_ids) or any(i[0] != directory_id[0] for i in all_ids):
            raise ValueError("Workload gate identities cross volumes or are duplicated.")
        self = cls.__new__(cls)
        self._runtime, self._raw, self._value = runtime, raw, value
        self._policy, self._directory_id, self._descriptor_id = policy, directory_id, descriptor_id
        self._locks = locks
        self._directory = runtime.checked_path("logs") / _GATE_DIRECTORY
        self._check()
        return self

    @property
    def policy(self):
        return self._policy

    def receipt(self):
        self._check()
        return self._raw.decode("ascii")

    def require_runtime(self, runtime):
        if (type(runtime) is not RuntimeRoot or runtime.root != self._runtime.root
                or runtime.runtime_id != self._runtime.runtime_id or runtime.config != self._runtime.config):
            raise ValueError("Workload gate belongs to a different generated runtime.")
        self._check()

    def _check(self):
        if (self._directory != self._runtime.checked_path("logs") / _GATE_DIRECTORY
                or _id(_directory(self._directory)) != self._directory_id):
            raise WorkloadGateUnavailable("Generated workload gate directory changed.")
        expected = {self._directory / name for name in (*self._locks, _DESCRIPTOR)}
        observed = set()
        with os.scandir(self._directory) as entries:
            for entry in entries:
                path = self._directory / entry.name
                if path not in expected:
                    raise WorkloadGateUnavailable("Unexpected generated workload lock evidence.")
                observed.add(path)
        if observed != expected:
            raise WorkloadGateUnavailable("Missing generated workload lock evidence.")
        if _read_marker(self._directory / _DESCRIPTOR) != (self._raw, self._descriptor_id):
            raise WorkloadGateUnavailable("Generated workload gate descriptor changed.")
        for name, identity in self._locks.items():
            expected_raw = _lock_record(self._value["gate_id"], self._runtime.runtime_id, name)
            if _read_marker(self._directory / name) != (expected_raw, identity):
                raise WorkloadGateUnavailable("Generated workload lock identity or bytes changed.")
        if _id(_directory(self._directory)) != self._directory_id:
            raise WorkloadGateUnavailable("Generated workload directory changed during validation.")

    @contextmanager
    def _hold_file(self, name):
        path = self._directory / name
        identity = self._locks[name]
        expected_raw = _lock_record(self._value["gate_id"], self._runtime.runtime_id, name)
        if _read_marker(path) != (expected_raw, identity):
            raise WorkloadGateUnavailable("Generated workload lock changed before open.")
        with path.open("rb+") as handle:
            info = os.fstat(handle.fileno())
            if _id(info) != identity or info.st_nlink != 1 or not stat.S_ISREG(info.st_mode):
                raise WorkloadGateUnavailable("Generated workload lock handle identity changed.")
            _nonblocking_lock(handle)
            if _read_marker(path) != (expected_raw, identity):
                raise WorkloadGateUnavailable("Generated workload lock changed after acquire.")
            yield handle

    def _take_available(self, stack, names, number):
        acquired = []
        for name in names:
            try:
                handle = stack.enter_context(self._hold_file(name))
            except WorkloadBusyError:
                continue
            acquired.append((name, handle))
            if len(acquired) == number:
                return tuple(acquired)
        raise WorkloadBusyError("Selected resource profile has no available workload capacity.")

    @contextmanager
    def hold(self, kind, *, development_mode=False, confirmed=False):
        """Nonblocking admission over task and weighted unit capacity.

        Partial reservations are released before returning refusal. The
        admission mutex is held only during acquisition; selected capacity
        locks remain live throughout the operation and die with the process.
        No automatic job recovery or implicit waiting occurs.
        """
        _require(self._runtime, development_mode, confirmed)
        weight = workload_weight(kind)
        self._check()
        with ExitStack() as capacity:
            with self._hold_file("admission.lock"):
                self._check()
                try:
                    tasks = self._take_available(
                        capacity, (f"task-{i}.lock" for i in range(self.policy.max_tasks)), 1)
                    units = self._take_available(
                        capacity, (f"unit-{i}.lock" for i in range(self.policy.resource_units)), weight)
                    self._check()
                    lease = WorkloadLease(self, kind, tasks + units)
                except BaseException:
                    # Roll back every partial lock while admission is still
                    # serialized, before another operation tries admission.
                    capacity.close()
                    raise
            try:
                lease.check()
                yield lease
            finally:
                lease._active = False


class WorkloadLease:
    """Process/thread-owner lifetime capability only, not job authorization."""

    def __init__(self, gate, kind, slots):
        self._gate, self._kind, self._slots = gate, kind, slots
        self._active, self._thread = True, get_ident()

    @property
    def kind(self):
        return self._kind

    @property
    def weight(self):
        return workload_weight(self._kind)

    def check(self):
        if not self._active or self._thread != get_ident():
            raise WorkloadGateUnavailable("Exact live workload lease on its owning thread required.")
        self._gate._check()
        for name, handle in self._slots:
            if handle.closed or _id(os.fstat(handle.fileno())) != self._gate._locks[name]:
                raise WorkloadGateUnavailable("Workload lease handle no longer matches.")


def optional_workload_admission(runtime, gate, kind, *, development_mode=False, confirmed=False):
    """Explicit generated integration seam; legacy callers without a gate unchanged.

    A supplied gate is mandatory for that call: mismatch, busy, or
    unavailable evidence propagates; never silently fall back to unrestricted
    execution. Later startup wiring must require the gate for every module.
    """
    if gate is None:
        return nullcontext()
    _require(runtime, development_mode, confirmed)
    if type(gate) is not RuntimeWorkloadGate:
        raise ValueError("Exact generated workload gate required.")
    gate.require_runtime(runtime)
    return gate.hold(kind, development_mode=True, confirmed=True)
