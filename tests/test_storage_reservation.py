"""Synthetic capacity samples only: no native volume or filesystem operations."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
import pytest

from game_archive_manager.library.drive_identity import (
    VolumeObservation, VolumeSnapshot, reconcile_volumes,
)
from game_archive_manager.library.storage_reservation import (
    ByteBudget, CapacityReading, CapacityScope, StorageDemand, StorageReservationLedger,
)

A = "01234567-89ab-4cde-8012-3456789abcde"
B = "11234567-89ab-4cde-8012-3456789abcde"
D, E, F = "D:\\", "E:\\", "F:\\"
SA, SB = CapacityScope(A, D), CapacityScope(B, E)


def view(*volumes, complete=True):
    return reconcile_volumes((), VolumeSnapshot(volumes or (
        VolumeObservation(A, (D, F)), VolumeObservation(B, (E,))), complete))


class Provider:
    def __init__(self, available=100, free=100):
        self.readings = {root: CapacityReading(available, free) for root in (D, E, F)}
        self.ids = {D: A, E: B, F: A}
        self.calls = []

    def root_volume_id(self, root):
        self.calls.append(("identity", root))
        return self.ids[root]

    def capacity(self, root):
        self.calls.append(("capacity", root))
        return self.readings[root]


def demand(job="one", download=20, output=30, scratch=10, output_volume=A):
    return StorageDemand(job, ByteBudget(A, download), ByteBudget(output_volume, output), ByteBudget(A, scratch))


def ledger(floor=10):
    return StorageReservationLedger(safety_floor_bytes=floor, development_mode=True)


def reserve(book, request=None, *, provider=None, scopes=(SA,), current=None):
    return book.try_reserve(request if request is not None else demand(),
        view=view() if current is None else current, scopes=scopes,
        provider=Provider() if provider is None else provider, capacity_authorized=True)


def test_same_volume_sums_all_coexisting_budgets_and_floor():
    book = ledger()
    p = Provider()
    r = reserve(book, provider=p)
    assert r.admitted and r.reservation.totals == ((A, 60),)
    row = r.volumes[0]
    assert (row.required_bytes, row.reserved_bytes, row.available_for_job_bytes, row.shortfall_bytes) == (60, 0, 90, 0)
    assert p.calls == [("identity", D), ("capacity", D), ("identity", D)]
    assert book.active == (r.reservation,)


def test_separate_download_output_budgets_and_atomic_multi_volume_deferral():
    book = ledger()
    p = Provider()
    p.readings[E] = CapacityReading(35, 35)
    r = reserve(book, demand(output_volume=B), provider=p, scopes=(SA, SB))
    assert not r.admitted and r.status == "deferred_insufficient_space"
    assert [(v.volume_id, v.required_bytes, v.shortfall_bytes) for v in r.volumes] == [(A, 30, 0), (B, 30, 5)]
    assert not book.active
    p.readings[E] = CapacityReading(40, 40)
    assert reserve(book, demand(output_volume=B), provider=p, scopes=(SA, SB)).admitted


@pytest.mark.parametrize("available,free", [(50, 100), (100, 50)])
def test_conservative_caller_and_volume_free_limit(available, free):
    r = reserve(ledger(), provider=Provider(available, free))
    assert r.status == "deferred_insufficient_space"
    assert r.volumes[0].observed_free_bytes == 50 and r.volumes[0].shortfall_bytes == 20


@pytest.mark.parametrize("role", ["download", "output", "scratch"])
def test_unknown_sizes_defer_without_probing(role):
    p = Provider()
    r = reserve(ledger(), demand(**{role: None}), provider=p)
    assert r.status == "deferred_unknown_size" and r.unknown_roles == (role,)
    assert not p.calls and not r.admitted


def test_missing_capacity_scope_defers_entire_job():
    book = ledger()
    r = reserve(book, demand(output_volume=B))
    assert r.status == "deferred_capacity_unknown"
    assert r.volumes[1].status == "capacity_unknown"
    assert r.volumes[1].shortfall_bytes is None and not book.active


@pytest.mark.parametrize("current", [
    view(complete=False), view(VolumeObservation(B, (D,))),
    view(VolumeObservation(A, ())), view(VolumeObservation(A, (F,))),
])
def test_unavailable_or_reassigned_root_never_probed(current):
    p = Provider()
    r = reserve(ledger(), provider=p, current=current)
    assert r.status == "deferred_capacity_unknown" and not p.calls


def test_identity_changes_during_capacity_observation():
    p = Provider()
    original = p.capacity
    def changed(root):
        reading = original(root)
        p.ids[root] = B
        return reading
    p.capacity = changed
    r = reserve(ledger(), provider=p)
    assert r.status == "deferred_capacity_unknown"
    assert r.evidence[0].reason == "volume_identity_changed"


def test_first_identity_mismatch_never_reads_capacity():
    p = Provider()
    p.ids[D] = B
    r = reserve(ledger(), provider=p)
    assert r.status == "deferred_capacity_unknown" and p.calls == [("identity", D)]


@pytest.mark.parametrize("bad", [None, 100, ("100", 100)])
def test_invalid_provider_capacity_fails_closed(bad):
    p = Provider()
    p.readings[D] = bad
    r = reserve(ledger(), provider=p)
    assert r.status == "deferred_capacity_unknown"


def test_capacity_exception_deferred():
    p = Provider()
    def unavailable(root):
        raise OSError("Synthetic unavailable")
    p.capacity = unavailable
    r = reserve(ledger(), provider=p)
    assert r.status == "deferred_capacity_unknown"
    assert "Synthetic unavailable" in r.evidence[0].reason


def test_multiple_letters_share_one_guid_reservation_and_fresh_samples():
    book = ledger()
    p = Provider()
    first = reserve(book, provider=p)
    second = reserve(book, demand("two", download=20, output=10, scratch=0),
                     provider=p, scopes=(CapacityScope(A, F),))
    assert second.admitted and second.volumes[0].reserved_bytes == 60
    p.readings[F] = CapacityReading(50, 50)
    third = reserve(book, demand("three", download=1, output=0, scratch=0),
                    provider=p, scopes=(CapacityScope(A, F),))
    assert third.status == "deferred_insufficient_space" and third.volumes[0].available_for_job_bytes == 0
    assert len(book.active) == 2


def test_release_requires_exact_active_token_and_stopped_writes():
    book = ledger()
    first = reserve(book).reservation
    with pytest.raises(PermissionError):
        book.release(first, writes_stopped=1)
    with pytest.raises(ValueError):
        book.release(replace(first), writes_stopped=True)
    assert len(book.active) == 1
    book.release(first, writes_stopped=True)
    assert not book.active
    second = reserve(book).reservation
    assert second.reservation_id != first.reservation_id
    with pytest.raises(ValueError):
        book.release(first, writes_stopped=True)
    assert book.active == (second,)


def test_duplicate_active_job_refused_before_provider():
    book = ledger()
    reserve(book)
    p = Provider()
    with pytest.raises(ValueError, match="already"):
        reserve(book, provider=p)
    assert not p.calls


def test_concurrent_jobs_cannot_overcommit_same_ledger():
    book = ledger(0)
    barrier = Barrier(2)
    def attempt(job):
        barrier.wait(timeout=5)
        return reserve(book, demand(job))
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = tuple(executor.map(attempt, ("one", "two")))
    assert sum(r.admitted for r in results) == 1
    assert {r.status for r in results} == {"reserved", "deferred_insufficient_space"}
    assert len(book.active) == 1


@pytest.mark.parametrize("bad", [-1, True, 1.5, "100", 2**64])
def test_invalid_byte_counts_rejected(bad):
    with pytest.raises(ValueError):
        ByteBudget(A, bad)
    with pytest.raises(ValueError):
        CapacityReading(bad, 100)
    with pytest.raises(ValueError):
        ledger(bad)


def test_aggregate_large_budgets_do_not_wrap():
    maximum = 2**64 - 1
    r = reserve(ledger(0), demand(download=maximum, output=maximum, scratch=1),
                provider=Provider(maximum, maximum))
    assert r.volumes[0].required_bytes == 2 * maximum + 1
    assert r.volumes[0].shortfall_bytes == maximum + 1
    assert not r.admitted


def test_gates_and_invalid_scopes_before_provider_access():
    p = Provider()
    with pytest.raises(PermissionError):
        StorageReservationLedger(safety_floor_bytes=0)
    book = ledger()
    with pytest.raises(PermissionError):
        book.try_reserve(demand(), view=view(), scopes=(SA,), provider=p, capacity_authorized=1)
    for scopes in ((SA, CapacityScope(A, F)), (SA, SB), [SA]):
        with pytest.raises(ValueError):
            reserve(book, provider=p, scopes=scopes)
    with pytest.raises(ValueError, match="zero-byte"):
        reserve(book, demand(download=0, output=0, scratch=0), provider=p, scopes=())
    assert not p.calls
