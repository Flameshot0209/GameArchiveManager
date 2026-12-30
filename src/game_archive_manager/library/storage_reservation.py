"""Development storage budgeting and single-process reservations.

Consumes explicit volume observations and trusted injected capacity samples.
No native probing, filesystem allocation, download, database or scheduler
integration. Full future byte budgets remain reserved until explicit release;
already written bytes may make this intentionally conservative. No guarantee
against external writers, quota changes, process restart or multiple ledgers.
"""
from __future__ import annotations

from dataclasses import dataclass
from threading import Lock
from typing import Protocol
from uuid import uuid4

from .drive_identity import (
    DriveRegistryView, normalize_drive_root, normalize_volume_id,
)

_MAX_BYTES = 2**64 - 1


def _bytes(value, name):
    if type(value) is not int or not 0 <= value <= _MAX_BYTES:
        raise ValueError(f"{name} must be an integer byte count in the unsigned 64-bit range.")
    return value


@dataclass(frozen=True)
class ByteBudget:
    volume_id: str
    bytes_required: int | None

    def __post_init__(self):
        object.__setattr__(self, "volume_id", normalize_volume_id(self.volume_id))
        if self.bytes_required is not None:
            _bytes(self.bytes_required, "Budget")


@dataclass(frozen=True)
class StorageDemand:
    job_id: str
    download: ByteBudget
    output: ByteBudget
    scratch: ByteBudget

    def __post_init__(self):
        if (not isinstance(self.job_id, str) or not self.job_id
                or self.job_id != self.job_id.strip() or any(ord(c) < 32 for c in self.job_id)):
            raise ValueError("A stable nonblank job ID is required.")
        if any(type(b) is not ByteBudget for b in (self.download, self.output, self.scratch)):
            raise ValueError("Explicit download, output and scratch budgets required.")

    @property
    def unknown_roles(self):
        return tuple(role for role in ("download", "output", "scratch")
                     if getattr(self, role).bytes_required is None)

    @property
    def totals(self):
        """Known positive future bytes, summed by volume; not a complete plan if unknown."""
        totals = {}
        for budget in (self.download, self.output, self.scratch):
            if budget.bytes_required:
                totals[budget.volume_id] = totals.get(budget.volume_id, 0) + budget.bytes_required
        return tuple(sorted(totals.items()))


@dataclass(frozen=True)
class CapacityScope:
    volume_id: str
    root: str

    def __post_init__(self):
        object.__setattr__(self, "volume_id", normalize_volume_id(self.volume_id))
        object.__setattr__(self, "root", normalize_drive_root(self.root))


@dataclass(frozen=True)
class CapacityReading:
    caller_available_bytes: int
    volume_free_bytes: int

    def __post_init__(self):
        _bytes(self.caller_available_bytes, "Caller-available capacity")
        _bytes(self.volume_free_bytes, "Volume free capacity")

    @property
    def usable_bytes(self):
        return min(self.caller_available_bytes, self.volume_free_bytes)


class CapacityProvider(Protocol):
    def root_volume_id(self, root: str) -> str: ...
    def capacity(self, root: str) -> CapacityReading: ...


@dataclass(frozen=True)
class CapacityEvidence:
    scope: CapacityScope
    reading: CapacityReading | None
    reason: str | None


@dataclass(frozen=True)
class VolumeBudget:
    volume_id: str
    required_bytes: int
    reserved_bytes: int
    safety_floor_bytes: int
    observed_free_bytes: int | None
    available_for_job_bytes: int | None
    shortfall_bytes: int | None
    status: str


@dataclass(frozen=True)
class Reservation:
    reservation_id: str
    demand: StorageDemand

    @property
    def totals(self):
        return self.demand.totals


@dataclass(frozen=True)
class ReservationDecision:
    demand: StorageDemand
    status: str
    unknown_roles: tuple[str, ...]
    evidence: tuple[CapacityEvidence, ...]
    volumes: tuple[VolumeBudget, ...]
    reservation: Reservation | None

    @property
    def admitted(self):
        return self.reservation is not None


def _validate_scopes(scopes, demand):
    if not isinstance(scopes, tuple) or any(type(s) is not CapacityScope for s in scopes):
        raise ValueError("Explicit capacity scopes required.")
    ids = {s.volume_id for s in scopes}
    roots = {s.root for s in scopes}
    if len(ids) != len(scopes) or len(roots) != len(scopes):
        raise ValueError("One explicit root per distinct volume required.")
    needed = {vid for vid, _ in demand.totals}
    if not ids.issubset(needed):
        raise ValueError("Capacity scope is not part of the known positive demand.")


def _observe(view, scope, provider):
    # Current complete evidence is mandatory. Do not probe a reused, offline,
    # unmounted or unknown root, even if its historical label matches.
    if not view.snapshot.complete:
        return CapacityEvidence(scope, None, "incomplete_volume_snapshot")
    observed = next((v for v in view.snapshot.observations if v.volume_id == scope.volume_id), None)
    if observed is None or scope.root not in observed.drive_roots:
        return CapacityEvidence(scope, None, "root_not_current_for_volume")
    try:
        if normalize_volume_id(provider.root_volume_id(scope.root)) != scope.volume_id:
            return CapacityEvidence(scope, None, "volume_identity_changed")
        reading = provider.capacity(scope.root)
        if normalize_volume_id(provider.root_volume_id(scope.root)) != scope.volume_id:
            return CapacityEvidence(scope, None, "volume_identity_changed")
        if type(reading) is not CapacityReading:
            raise ValueError("Invalid capacity provider reading.")
        return CapacityEvidence(scope, reading, None)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        return CapacityEvidence(scope, None, f"capacity_unavailable: {exc}")


def _evaluate_budget(demand, observed, active_reservations, floor):
    by_id = {e.scope.volume_id: e for e in observed}
    reserved = {}
    for active in active_reservations:
        for vid, amount in active.totals:
            reserved[vid] = reserved.get(vid, 0) + amount
    rows = []
    for vid, amount in demand.totals:
        existing = reserved.get(vid, 0)
        evidence = by_id.get(vid)
        if evidence is None or evidence.reading is None:
            rows.append(VolumeBudget(vid, amount, existing, floor,
                                     None, None, None, "capacity_unknown"))
            continue
        free = evidence.reading.usable_bytes
        available = max(0, free - existing - floor)
        shortfall = max(0, amount - available)
        rows.append(VolumeBudget(vid, amount, existing, floor, free, available,
                                 shortfall, "insufficient_space" if shortfall else "fits"))
    if any(r.status == "capacity_unknown" for r in rows):
        status = "deferred_capacity_unknown"
    elif any(r.shortfall_bytes for r in rows):
        status = "deferred_insufficient_space"
    else:
        status = "reserved"
    return status, tuple(rows)


class StorageReservationLedger:
    """One isolated in-memory ledger; fresh sampling and admission serialized.

    All volumes must fit before any reservation is issued. Reservations are
    advisory, not OS allocations. Keep the full budget until the owning job has
    actually stopped writing; caller must explicitly confirm release. There is
    no crash recovery, lease expiry, progress credit or cross-process locking.
    """

    def __init__(self, *, safety_floor_bytes, development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit development-only ledger opt-in required.")
        self._floor = _bytes(safety_floor_bytes, "Safety floor")
        self._lock = Lock()
        self._active = {}

    @property
    def active(self):
        with self._lock:
            return tuple(self._active.values())

    def try_reserve(self, demand, *, view, scopes, provider, capacity_authorized=False):
        if capacity_authorized is not True:
            raise PermissionError("Explicit capacity observation authorization required.")
        if type(demand) is not StorageDemand or type(view) is not DriveRegistryView:
            raise ValueError("Exact job demand and volume view required.")
        _validate_scopes(scopes, demand)
        with self._lock:
            if demand.job_id in self._active:
                raise ValueError("Job already has an active reservation.")
            if demand.unknown_roles:
                return ReservationDecision(demand, "deferred_unknown_size", demand.unknown_roles, (), (), None)
            if not demand.totals:
                raise ValueError("An entirely zero-byte demand cannot reserve space.")
            observed = tuple(_observe(view, s, provider) for s in scopes)
            status, rows = _evaluate_budget(demand, observed, self._active.values(), self._floor)
            token = None
            if status == "reserved":
                token = Reservation(str(uuid4()), demand)
                self._active[demand.job_id] = token
            return ReservationDecision(demand, status, (), observed, tuple(rows), token)

    def release(self, reservation, *, writes_stopped=False):
        if writes_stopped is not True:
            raise PermissionError("Explicit confirmation that job writes have stopped required.")
        with self._lock:
            if (type(reservation) is not Reservation
                    or self._active.get(reservation.demand.job_id) is not reservation):
                raise ValueError("Exact active reservation required.")
            del self._active[reservation.demand.job_id]
