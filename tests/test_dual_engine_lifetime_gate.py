"""Independent lock lifetimes, serialized admission and fail-closed identity."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
import sqlite3
import subprocess
import sys
from uuid import uuid4

import pytest

from game_archive_manager.library.cooperative_worker_gate import (
    CooperativeWorkerGate, WorkerBusyError, WorkerGateStore,
)
from game_archive_manager.library.dual_engine_lifetime_gate import DualEngineLifetimeGate
from test_persistent_job_journal import journal
from test_persistent_storage_reservations import store


@pytest.fixture
def dual(journal, store):
    return DualEngineLifetimeGate.create(journal, store, development_mode=True)


def reopen(dual, journal, store):
    return DualEngineLifetimeGate.open(dual.store, journal, store, development_mode=True)


def test_independent_lifetime_and_serialized_admission(dual, journal, store):
    other = reopen(dual, journal, store)
    before = journal.history(), store.history()
    with dual.hold_engine("download") as download, other.hold_engine("extract") as extract:
        assert download.verify() == "download"
        assert extract.verify() == "extract"
        for gate in (dual, other):
            with pytest.raises(WorkerBusyError):
                with gate.hold_engine("download"):
                    pytest.fail("Duplicate download lifetime")
            with pytest.raises(WorkerBusyError):
                with gate.hold_engine("extract"):
                    pytest.fail("Duplicate extraction lifetime")
        with dual.admission(download) as admission:
            assert admission.verify() == "download"
            with pytest.raises(WorkerBusyError):
                with other.admission(extract):
                    pytest.fail("Concurrent admission")
        with other.admission(extract) as admission2:
            assert admission2.verify() == "extract"
        with pytest.raises(RuntimeError, match="live admission"):
            admission.verify()
        assert download.verify() == "download"
    assert (journal.history(), store.history()) == before
    with pytest.raises(RuntimeError, match="live engine"):
        download.verify()
    with pytest.raises(RuntimeError, match="live engine"):
        admission2.verify()


def test_same_gate_two_threads_and_thread_bound_capability(dual):
    with dual.hold_engine("download") as download, ThreadPoolExecutor(max_workers=1) as pool:
        def opposite():
            with dual.hold_engine("extract") as lease:
                with dual.admission(lease) as admitted:
                    return admitted.verify()
        assert pool.submit(opposite).result(timeout=10) == "extract"
        with pytest.raises(RuntimeError, match="owning thread"):
            pool.submit(download.verify).result(timeout=10)
        with dual.admission(download) as admitted:
            with pytest.raises(RuntimeError, match="owning thread"):
                pool.submit(admitted.verify).result(timeout=10)


def test_native_process_engine_lock_independence_and_exit(dual):
    path = dual.store.locks[1].path
    script = ("import sqlite3,sys; "
              "db=sqlite3.connect(sys.argv[1],timeout=0); "
              "db.execute('BEGIN IMMEDIATE'); print('LOCKED',flush=True); "
              "sys.stdin.readline()")
    with subprocess.Popen([sys.executable, "-B", "-c", script, str(path)],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as process:
        with ThreadPoolExecutor(max_workers=1) as pool:
            try:
                assert pool.submit(process.stdout.readline).result(timeout=10).strip() == "LOCKED"
                with pytest.raises(WorkerBusyError):
                    with dual.hold_engine("download"):
                        pytest.fail("Cross-process engine entered")
                with dual.hold_engine("extract") as extract:
                    with dual.admission(extract) as admission:
                        assert admission.verify() == "extract"
            finally:
                if process.poll() is None:
                    try:
                        process.communicate(input="exit\n", timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate(timeout=10)
        assert process.returncode == 0
    with dual.hold_engine("download") as lease:
        assert lease.verify() == "download"


def test_legacy_protocol_cannot_share_primary_gate(dual, journal, store):
    with pytest.raises(FileExistsError):
        CooperativeWorkerGate.create(journal, store, development_mode=True)
    primary = dual.store.locks[0]
    legacy = WorkerGateStore(primary.path, dual.store.gate_id,
                             primary.file_identity, journal.store)
    with pytest.raises(ValueError, match="identity"):
        CooperativeWorkerGate.open(legacy, journal, store, development_mode=True)


def test_existing_legacy_gate_prevents_dual_creation(journal, store):
    legacy = CooperativeWorkerGate.create(journal, store, development_mode=True)
    before = legacy.store.path.read_bytes()
    with pytest.raises(FileExistsError):
        DualEngineLifetimeGate.create(journal, store, development_mode=True)
    assert legacy.store.path.read_bytes() == before
    assert not (legacy.store.path.parent / "worker_gate.download.sqlite3").exists()
    with legacy.hold():
        pass


@pytest.mark.parametrize("kind", [True, None, "admission", "DOWNLOAD"])
def test_invalid_engine_kind(dual, kind):
    with pytest.raises(ValueError, match="engine kind"):
        with dual.hold_engine(kind):
            pytest.fail("Invalid engine entered")


def test_exact_opt_in_store_and_lease(dual, journal, store):
    with pytest.raises(PermissionError):
        DualEngineLifetimeGate.open(dual.store, journal, store, development_mode=1)
    with pytest.raises(ValueError, match="identity"):
        DualEngineLifetimeGate.open(replace(dual.store, gate_id=str(uuid4())),
                                   journal, store, development_mode=True)
    other = reopen(dual, journal, store)
    with dual.hold_engine("download") as lease:
        with pytest.raises(ValueError, match="this gate"):
            with other.admission(lease):
                pytest.fail("Foreign handle lease")
        with pytest.raises(ValueError, match="Exact engine lease"):
            with dual.admission(object()):
                pytest.fail("Forged lease")
    with pytest.raises(RuntimeError, match="live engine"):
        with dual.admission(lease):
            pytest.fail("Expired lease")


def test_exception_releases_admission_and_engine(dual):
    with pytest.raises(RuntimeError, match="fixture"):
        with dual.hold_engine("download") as lease:
            with dual.admission(lease):
                raise RuntimeError("fixture failure")
    with dual.hold_engine("download") as new:
        with dual.admission(new) as admitted:
            assert admitted.verify() == "download"
    with pytest.raises(RuntimeError, match="live engine"):
        lease.verify()


@pytest.mark.parametrize("role", [0, 1, 2])
def test_tampered_metadata_refuses_admission(dual, journal, store, role):
    before = journal.history(), store.history()
    with closing(sqlite3.connect(dual.store.locks[role].path)) as db, db:
        db.execute("PRAGMA user_version=99")
    with pytest.raises(ValueError, match="identity"):
        with dual.hold_engine("download") as lease:
            with dual.admission(lease):
                pytest.fail("Tampered gate admitted")
    assert (journal.history(), store.history()) == before


def test_replaced_lock_refused_even_for_other_engine(dual):
    path = dual.store.locks[2].path
    path.rename(path.with_suffix(".old"))
    path.write_bytes(b"replacement")
    with pytest.raises(ValueError, match="identity"):
        with dual.hold_engine("download"):
            pytest.fail("Replaced lock admitted")
