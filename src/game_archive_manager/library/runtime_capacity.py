"""Shared real-volume future-byte reservations for the application acquisition lanes.

Claims live only while a stage owns an active writer. Actual on-disk bytes are
resampled, including after restart; durable pipeline receipts track the job.
External writers can still change capacity, so every chunk is checked and
write errors remain non-successful. No OS allocation or volume enumeration.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import os
from pathlib import Path
import shutil
from threading import RLock

from .storage_reservation import CapacityReading

DEFAULT_FLOOR = 64 * 1024**2
DEFAULT_OVERHEAD = 1024**2
_WAIT_LABEL = {"download":"Waiting for download space", "extract":"Waiting for output space"}


class CapacityWait(RuntimeError):
    def __init__(self, role, reason):
        if role not in _WAIT_LABEL:
            raise ValueError("Unknown storage lane")
        self.role = role
        super().__init__(_WAIT_LABEL[role] + ": " + str(reason))


def _native_sample(path):
    from .pipeline_archive import _check_path
    root = _check_path(path)
    if not root.is_dir():
        raise ValueError("Authorized capacity directory is unavailable")
    if os.name == "nt":
        from .windows_storage_capacity import _NativeCapacityApi
        drive = root.anchor
        api = _NativeCapacityApi()
        with api.quiet_errors():
            volume = api.root_volume_id(drive)
            reading = api.capacity(volume)
            if api.root_volume_id(drive) != volume:
                raise ValueError("Volume identity changed during capacity query")
        return volume, reading
    before = root.stat().st_dev
    free = shutil.disk_usage(root).free
    if root.stat().st_dev != before:
        raise ValueError("Volume identity changed during capacity query")
    return str(before), CapacityReading(free, free)


@dataclass(eq=False)
class _Claim:
    gate: object
    root: Path
    role: str
    volume: str
    remaining: int
    overhead: int

    def write(self, output, block):
        return self.gate._write(self, output, block)


class RuntimeCapacityGate:
    """One shared gate, independent claims for download and extraction."""
    def __init__(self, *, floor=DEFAULT_FLOOR, sample=None):
        if type(floor) is not int or floor < 0:
            raise ValueError("Explicit nonnegative capacity floor required")
        self.floor = floor
        self.sample = _native_sample if sample is None else sample
        self._lock = RLock()
        self._active = set()

    def _observe(self, root, role):
        try:
            volume, reading = self.sample(root)
        except OSError as exc:
            raise CapacityWait(role, "capacity unavailable") from exc
        if type(volume) is not str or not volume or type(reading) is not CapacityReading:
            raise ValueError("Invalid capacity observation")
        return volume, reading.usable_bytes

    def shared_volume(self, first, second):
        with self._lock:
            a, _ = self._observe(first, "download")
            b, _ = self._observe(second, "extract")
            return a == b

    def report(self, staging, destination):
        """Advisory read of the exact same reservations and free-byte evidence."""
        with self._lock:
            rows = []
            for role, path in (("download", staging), ("extract", destination)):
                try:
                    volume, free = self._observe(path, role)
                    reserved = sum(c.remaining+c.overhead for c in self._active if c.volume == volume)
                    rows.append({"role":role, "path":str(path), "volume":volume, "free":free,
                                 "reserved":reserved, "floor":self.floor,
                                 "available":max(0,free-reserved-self.floor), "error":None})
                except (OSError, ValueError, CapacityWait) as exc:
                    rows.append({"role":role, "path":str(path), "error":str(exc)})
            return tuple(rows)

    def _check(self, claim, needed, free):
        others = sum(other.remaining + other.overhead for other in self._active
                     if other is not claim and other.volume == claim.volume)
        required = max(needed, claim.remaining) + claim.overhead + self.floor + others
        if free < required:
            raise CapacityWait(claim.role, f"{required-free:,} additional bytes needed "
                               f"(available {free:,}; includes active reservations and safety margin)")

    @contextmanager
    def reserve(self, root, role, amount, *, overhead=DEFAULT_OVERHEAD):
        if role not in _WAIT_LABEL or any(type(n) is not int or n < 0 for n in (amount, overhead)):
            raise ValueError("Invalid capacity request")
        root = Path(root)
        with self._lock:
            volume, free = self._observe(root, role)
            claim = _Claim(self, root, role, volume, amount, overhead)
            self._check(claim, amount, free)
            self._active.add(claim)
        try:
            yield claim
        finally:
            with self._lock:
                self._active.remove(claim)

    def _write(self, claim, output, block):
        with self._lock:
            if claim not in self._active:
                raise ValueError("Storage claim is no longer active")
            volume, free = self._observe(claim.root, claim.role)
            if volume != claim.volume:
                raise ValueError("Storage volume changed during active acquisition")
            self._check(claim, len(block), free)
            count = output.write(block)
            if count != len(block):
                raise OSError("Incomplete file write")
            claim.remaining = max(0, claim.remaining - count)
            return count
