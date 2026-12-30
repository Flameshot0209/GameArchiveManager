"""Isolated durable reservations; no native capacity queries or actual job writes."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import json
import sqlite3
from threading import Barrier

import pytest

from game_archive_manager.library.persistent_storage_reservations import PersistentStorageReservations
from test_storage_reservation import A, B, D, E, F, SA, SB, Provider, demand, view, CapacityScope, CapacityReading

SCOPE = "synthetic-reservations"


@pytest.fixture
def store(tmp_path):
    service = PersistentStorageReservations.create(tmp_path.resolve(), SCOPE, safety_floor_bytes=10,
                                                   development_mode=True)
    yield service
    service.close()


def reopen(store):
    return PersistentStorageReservations.open(store.store, SCOPE, development_mode=True)


def admit(store, request=None, scopes=(SA,), provider=None, current=None):
    preview = store.preview_admission(demand() if request is None else request, scopes)
    return store.confirm_admission(preview, view=view() if current is None else current,
        provider=Provider() if provider is None else provider, capacity_authorized=True, confirmed=True)


def release(store, token, reason="Fixture writer stopped"):
    preview = store.preview_release(token.reservation_id, reason=reason)
    return store.confirm_release(preview, writes_stopped=True, confirmed=True)


def backups(store):
    return tuple(store.store.path.parent.glob("pre_reservation.*.sqlite3"))


def test_preview_read_only_and_outstanding_survives_close_and_reopen(store):
    before = store.store.path.read_bytes()
    p = Provider()
    preview = store.preview_admission(demand(), (SA,))
    assert preview.previous_history == () and not p.calls
    assert store.store.path.read_bytes() == before and not backups(store)
    result = store.confirm_admission(preview, view=view(), provider=p,
                                    capacity_authorized=True, confirmed=True)
    assert result.decision.admitted and result.saved.revision == 1
    assert result.backup_path.is_file()
    with closing(sqlite3.connect(result.backup_path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT COUNT(*) FROM reservation_history").fetchone() == (0,)
    token = result.decision.reservation
    store.close()
    opened = reopen(store)
    try:
        assert opened.outstanding == (token,)
        assert opened.history() == (result.saved,)
        r = admit(opened, demand("two"))
        assert r.decision.status == "deferred_insufficient_space"
        assert r.decision.volumes[0].reserved_bytes == 60
        assert r.saved is None and r.backup_path is None
        assert len(backups(opened)) == 1
    finally:
        opened.close()


def test_release_requires_review_and_stopped_attestation_after_restart(store):
    token = admit(store).decision.reservation
    opened = reopen(store)
    try:
        preview = opened.preview_release(token.reservation_id, reason="Confirmed stopped")
        for args in (dict(confirmed=True), dict(writes_stopped=True), dict(confirmed=True, writes_stopped=1)):
            with pytest.raises(PermissionError):
                opened.confirm_release(preview, **args)
        with pytest.raises(ValueError, match="current issued"):
            opened.confirm_release(replace(preview), confirmed=True, writes_stopped=True)
        assert store.outstanding == (token,)
        result = opened.confirm_release(preview, confirmed=True, writes_stopped=True)
        assert result.saved.action == "release" and result.saved.reason == "Confirmed stopped"
        assert result.backup_path.is_file()
        assert not store.outstanding and len(store.history()) == 2
        again = admit(store).decision.reservation
        assert again.reservation_id != token.reservation_id
        with pytest.raises(ValueError, match="outstanding"):
            opened.preview_release(token.reservation_id, reason="Old token")
    finally:
        opened.close()


def test_shared_guid_and_multiple_volumes_persist_across_handles(store):
    r = admit(store, demand(output_volume=B), scopes=(SA, SB))
    assert r.decision.reservation.totals == ((A, 30), (B, 30))
    opened = reopen(store)
    try:
        request = demand("two", download=61, output=0, scratch=0)
        result = admit(opened, request, scopes=(CapacityScope(A, F),))
        assert not result.decision.admitted
        assert result.decision.volumes[0].reserved_bytes == 30
        assert result.decision.volumes[0].shortfall_bytes == 1
        assert opened.outstanding == store.outstanding
    finally:
        opened.close()


@pytest.mark.parametrize("kind", ["unknown_size", "capacity_unknown", "insufficient_space"])
def test_deferral_does_not_persist_or_backup(store, kind):
    request = demand(download=None) if kind == "unknown_size" else demand()
    scopes = () if kind == "capacity_unknown" else (SA,)
    p = Provider(20, 20) if kind == "insufficient_space" else Provider()
    before = store.store.path.read_bytes()
    result = admit(store, request, scopes=scopes, provider=p)
    assert result.decision.status == "deferred_" + kind
    assert result.saved is result.backup_path is None
    assert not store.history() and not backups(store)
    assert store.store.path.read_bytes() == before
    if kind == "unknown_size":
        assert not p.calls


def test_fresh_capacity_and_identity_changes_refuse_admission(store):
    p = Provider()
    preview = store.preview_admission(demand(), (SA,))
    p.readings[D] = CapacityReading(20, 20)
    assert store.confirm_admission(preview, view=view(), provider=p,
        capacity_authorized=True, confirmed=True).decision.status == "deferred_insufficient_space"
    preview = store.preview_admission(demand(), (SA,))
    p.ids[D] = B
    p.calls.clear()
    result = store.confirm_admission(preview, view=view(), provider=p,
                                     capacity_authorized=True, confirmed=True)
    assert result.decision.status == "deferred_capacity_unknown"
    assert p.calls == [("identity", D)]
    assert not store.history()


def test_admission_gates_and_duplicate_job_before_sampling(store):
    p = Provider()
    preview = store.preview_admission(demand(), (SA,))
    for args in (dict(confirmed=True), dict(capacity_authorized=True), dict(confirmed=1, capacity_authorized=True)):
        with pytest.raises(PermissionError):
            store.confirm_admission(preview, view=view(), provider=p, **args)
    with pytest.raises(ValueError, match="current issued"):
        store.confirm_admission(replace(preview), view=view(), provider=p, confirmed=True, capacity_authorized=True)
    assert not p.calls and not store.history()
    admit(store)
    with pytest.raises(ValueError, match="outstanding"):
        store.preview_admission(demand(), (SA,))


def test_concurrent_handle_admissions_require_fresh_preview_and_do_not_overcommit(store):
    other = reopen(store)
    barrier = Barrier(2)
    def attempt(handle, job):
        p = handle.preview_admission(demand(job), (SA,))
        barrier.wait(timeout=5)
        try:
            return handle.confirm_admission(p, view=view(), provider=Provider(),
                                            capacity_authorized=True, confirmed=True)
        except ValueError as exc:
            assert "history changed" in str(exc)
            return None
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(attempt, store, "one")
            b = pool.submit(attempt, other, "two")
            results = (a.result(timeout=20), b.result(timeout=20))
        assert sum(r is not None and r.decision.admitted for r in results) == 1
        assert len(store.outstanding) == 1
        loser = "two" if results[0] is not None else "one"
        assert admit(other, demand(loser)).decision.status == "deferred_insufficient_space"
    finally:
        other.close()


def test_release_stale_preview_after_other_handle_admits(store):
    first = admit(store, demand(download=20, output=0, scratch=0)).decision.reservation
    preview = store.preview_release(first.reservation_id, reason="Stopped")
    other = reopen(store)
    try:
        assert admit(other, demand("two", download=20, output=0, scratch=0)).decision.admitted
        with pytest.raises(ValueError, match="history changed"):
            store.confirm_release(preview, confirmed=True, writes_stopped=True)
        assert len(store.outstanding) == 2
    finally:
        other.close()


@pytest.mark.parametrize("action", ["admit", "release"])
def test_backup_failure_refuses_mutation(store, monkeypatch, action):
    token = admit(store).decision.reservation if action == "release" else None
    before = store.history()
    def fail(*args):
        raise OSError("Synthetic backup failure")
    monkeypatch.setattr(store, "_backup", fail)
    with pytest.raises(OSError, match="backup failure"):
        if token is None:
            admit(store)
        else:
            release(store, token)
    assert store.history() == before


@pytest.mark.parametrize("action", ["admit", "release"])
def test_post_insert_failure_rolls_back(store, monkeypatch, action):
    token = admit(store).decision.reservation if action == "release" else None
    prior = store.history()
    original = store._read
    def fail(db):
        rows = original(db)
        if len(rows) > len(prior):
            raise ValueError("Synthetic post-insert failure")
        return rows
    monkeypatch.setattr(store, "_read", fail)
    with pytest.raises(ValueError, match="post-insert"):
        if token is None:
            admit(store)
        else:
            release(store, token)
    assert store.history() == prior
    assert len(backups(store)) == len(prior) + 1


@pytest.mark.parametrize("tamper", ["capacity", "action", "revision", "json", "release"])
def test_invalid_history_rejected_on_reopen(store, tamper):
    token = admit(store).decision.reservation
    if tamper == "release":
        release(store, token)
    with closing(sqlite3.connect(store.store.path)) as db, db:
        rev = 2 if tamper == "release" else 1
        raw = db.execute("SELECT payload_json FROM reservation_history WHERE revision=?", (rev,)).fetchone()[0]
        data = json.loads(raw)
        if tamper == "revision":
            db.execute("UPDATE reservation_history SET revision=3 WHERE revision=1")
        else:
            if tamper == "capacity":
                data["evidence"][0]["reading"]["caller_available_bytes"] = 1
            elif tamper == "action":
                data["action"] = "unknown"
            elif tamper == "release":
                data["reservation"]["demand"]["download"]["bytes_required"] += 1
            encoded = json.dumps(data, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
            db.execute("UPDATE reservation_history SET payload_json=? WHERE revision=?",
                       (encoded + (" " if tamper == "json" else ""), rev))
    with pytest.raises(ValueError):
        reopen(store)


def test_identity_scope_and_floor_binding(store):
    for descriptor in (replace(store.store, safety_floor_bytes=0),
                       replace(store.store, store_id="01234567-89ab-4cde-8012-3456789abcde"),
                       replace(store.store, file_identity=(0, 0))):
        with pytest.raises(ValueError):
            PersistentStorageReservations.open(descriptor, SCOPE, development_mode=True)
    with pytest.raises(ValueError):
        PersistentStorageReservations.open(store.store, "other", development_mode=True)
    with pytest.raises(PermissionError):
        PersistentStorageReservations.open(store.store, SCOPE)


def test_replaced_file_identity_refused(store):
    path = store.store.path
    original = path.with_suffix(".preserved")
    path.rename(original)
    path.write_bytes(original.read_bytes())
    with pytest.raises(ValueError, match="identity"):
        store.history()
    with pytest.raises(ValueError, match="identity"):
        reopen(store)
