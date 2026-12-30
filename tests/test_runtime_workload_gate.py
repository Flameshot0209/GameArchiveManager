"""Cooperating per-runtime profile capacity, crash release and real module seams."""
from contextlib import ExitStack
from pathlib import Path
import os
import subprocess
import sys
import time

import pytest

from game_archive_manager.core.runtime_root import RuntimeRoot, RuntimeConfig
from game_archive_manager.core.runtime_run import RuntimeFixtureRun
from game_archive_manager.core import runtime_workload_gate as m
from game_archive_manager.library import generated_import_recovery as recovery
from game_archive_manager.library import generated_spreadsheet_export as exports
from test_generated_import_recovery import fixture, files

OPT = dict(development_mode=True, confirmed=True)
STOPPED = dict(OPT, writes_stopped=True)


def generated(tmp_path, mode="portable", profile="conservative"):
    root = RuntimeRoot.create(tmp_path / "runtime", RuntimeConfig(mode, profile), **OPT)
    return root, m.RuntimeWorkloadGate.create(root, **OPT)


@pytest.mark.parametrize("mode,profile,tasks,units", [
    ("portable", "conservative", 1, 2),
    ("standard", "balanced", 2, 3),
    ("standard", "performance", 4, 6),
])
def test_profile_task_and_weighted_capacity_across_reopened_handles(tmp_path, mode, profile, tasks, units):
    runtime, gate = generated(tmp_path, mode, profile)
    first_run = RuntimeFixtureRun.create(runtime, **OPT)
    second_run = RuntimeFixtureRun.create(runtime, **OPT)
    reopened = RuntimeRoot.open(runtime.root, runtime.runtime_id, runtime.config, development_mode=True)
    other = m.RuntimeWorkloadGate.open(reopened, gate.receipt(), **OPT)
    assert gate.policy == other.policy == m.WorkloadPolicy(profile, tasks, units)
    assert first_run.directory != second_run.directory
    before = files(runtime.checked_path("logs") / "gam-workload-admission")
    # Lightweight operations are still bounded by the global task ceiling.
    with ExitStack() as held:
        for index in range(tasks):
            lease = held.enter_context((gate if index % 2 else other).hold("download", **OPT))
            assert lease.weight == 1 and lease.kind == "download"
            lease.check()
        with pytest.raises(m.WorkloadBusyError):
            with gate.hold("export", **OPT):
                pytest.fail("Task ceiling exceeded.")
    with pytest.raises(m.WorkloadGateUnavailable):
        lease.check()
    if profile == "balanced":
        with gate.hold("extraction", **OPT):
            # One task slot remains, but the second two-unit operation cannot fit.
            with pytest.raises(m.WorkloadBusyError):
                with other.hold("import", **OPT):
                    pytest.fail("Weighted capacity exceeded.")
            # Failed partial task/unit reservation must not leak.
            with other.hold("export", **OPT) as light:
                light.check()
                with pytest.raises(m.WorkloadBusyError):
                    with gate.hold("verification", **OPT):
                        pytest.fail("Task ceiling exceeded.")
    elif profile == "performance":
        with ExitStack() as held:
            for kind in ("extraction", "import", "recovery"):
                assert held.enter_context(gate.hold(kind, **OPT)).weight == 2
            with pytest.raises(m.WorkloadBusyError):
                with other.hold("transfer", **OPT):
                    pytest.fail("Weighted capacity exceeded.")
    else:
        with gate.hold("recovery", **OPT):
            with pytest.raises(m.WorkloadBusyError):
                with other.hold("download", **OPT):
                    pytest.fail("Conservative task ceiling exceeded.")
    with other.hold("import", **OPT) as final:
        final.check()
    assert files(runtime.checked_path("logs") / "gam-workload-admission") == before


@pytest.mark.parametrize("mode,profile", [("standard", "conservative"), ("portable", "balanced")])
def test_real_cross_process_capacity_and_abrupt_exit_release(tmp_path, mode, profile):
    runtime, gate = generated(tmp_path, mode, profile)
    receipt = gate.receipt()
    marker = tmp_path / "held"
    code = r"""
import sys, time
from pathlib import Path
from game_archive_manager.core.runtime_root import RuntimeRoot, RuntimeConfig
from game_archive_manager.core.runtime_workload_gate import RuntimeWorkloadGate
root, uid, mode, profile, receipt, marker = sys.argv[1:]
runtime = RuntimeRoot.open(Path(root), uid, RuntimeConfig(mode, profile), development_mode=True)
gate = RuntimeWorkloadGate.open(runtime, receipt, development_mode=True, confirmed=True)
with gate.hold("import", development_mode=True, confirmed=True) as lease:
    lease.check()
    Path(marker).touch()
    while True:
        time.sleep(.1)
"""
    proc = subprocess.Popen([sys.executable, "-B", "-c", code, str(runtime.root), runtime.runtime_id,
                             mode, profile, receipt, str(marker)],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=dict(os.environ))
    try:
        until = time.monotonic() + 60
        while not marker.exists() and proc.poll() is None and time.monotonic() < until:
            time.sleep(.05)
        assert marker.exists(), "Child did not acquire workload lease."
        if profile == "balanced":
            with pytest.raises(m.WorkloadBusyError):
                with gate.hold("extraction", **OPT):
                    pytest.fail("Cross-process weighted cap exceeded.")
            with gate.hold("export", **OPT):
                with pytest.raises(m.WorkloadBusyError):
                    with gate.hold("download", **OPT):
                        pytest.fail("Cross-process task cap exceeded.")
        else:
            with pytest.raises(m.WorkloadBusyError):
                with gate.hold("export", **OPT):
                    pytest.fail("Cross-process conservative cap exceeded.")
        proc.kill()
        proc.communicate(timeout=20)
        with gate.hold("extraction", **OPT) as lease:
            lease.check()
        # The OS releases the gate, not any real job or persistent journal.
        assert gate.receipt() == receipt
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=20)


@pytest.mark.parametrize("case", ["descriptor", "changed_lock", "replaced_lock", "missing_lock", "foreign_file"])
def test_gate_refuses_changed_receipt_and_lock_evidence_without_cleanup(tmp_path, case):
    runtime, gate = generated(tmp_path)
    receipt = gate.receipt()
    directory = runtime.checked_path("logs") / "gam-workload-admission"
    path = directory / "task-0.lock"
    if case == "descriptor":
        descriptor = directory / "gate.json"
        descriptor.write_bytes(descriptor.read_bytes() + b" ")
    elif case == "changed_lock":
        path.write_bytes(path.read_bytes() + b"changed")
    elif case == "replaced_lock":
        old = tmp_path / "old.lock"
        path.rename(old)
        path.write_bytes(old.read_bytes())
    elif case == "missing_lock":
        path.unlink()
    else:
        (directory / "foreign.txt").write_bytes(b"retain")
    before = files(directory)
    with pytest.raises((ValueError, OSError, m.WorkloadGateUnavailable)):
        m.RuntimeWorkloadGate.open(runtime, receipt, **OPT)
    with pytest.raises((ValueError, OSError, m.WorkloadGateUnavailable)):
        with gate.hold("download", **OPT):
            pytest.fail("Changed gate evidence accepted.")
    assert files(directory) == before


def test_explicit_receipt_profile_runtime_and_creation_are_required(tmp_path):
    root = RuntimeRoot.create(tmp_path / "runtime", RuntimeConfig("portable", "balanced"), **OPT)
    with pytest.raises(PermissionError):
        m.RuntimeWorkloadGate.create(root, development_mode=True)
    assert not (root.checked_path("logs") / "gam-workload-admission").exists()
    gate = m.RuntimeWorkloadGate.create(root, **OPT)
    receipt = gate.receipt()
    directory = root.checked_path("logs") / "gam-workload-admission"
    before = files(directory)
    with pytest.raises(FileExistsError):
        m.RuntimeWorkloadGate.create(root, **OPT)
    with pytest.raises(PermissionError):
        m.RuntimeWorkloadGate.open(root, receipt, development_mode=True)
    with pytest.raises(PermissionError):
        with gate.hold("download", development_mode=True):
            pytest.fail("Unconfirmed gate operation allowed.")
    for invalid in (None, "", receipt + " ", receipt.replace('"balanced"', '"performance"')):
        with pytest.raises(ValueError):
            m.RuntimeWorkloadGate.open(root, invalid, **OPT)
    with pytest.raises(ValueError):
        with gate.hold("unknown-operation", **OPT):
            pytest.fail("Unknown workload admitted.")
    with pytest.raises(ValueError):
        with m.optional_workload_admission(root, object(), "download", **OPT):
            pytest.fail("Invalid gate admitted.")
    other_root = RuntimeRoot.create(tmp_path / "other-runtime", RuntimeConfig("portable", "balanced"), **OPT)
    other = m.RuntimeWorkloadGate.create(other_root, **OPT)
    with pytest.raises(ValueError):
        m.RuntimeWorkloadGate.open(other_root, receipt, **OPT)
    with pytest.raises(ValueError):
        gate.require_runtime(other_root)
    with gate.hold("import", **OPT):
        with other.hold("import", **OPT) as lease:
            lease.check()  # explicitly per runtime, not a machine-wide limit
    assert files(directory) == before


def test_unsupported_partial_lock_failure_releases_capacity(tmp_path, monkeypatch):
    runtime, gate = generated(tmp_path)
    directory = runtime.checked_path("logs") / "gam-workload-admission"
    before = files(directory)
    original = m._nonblocking_lock
    def refused(handle):
        if Path(handle.name).name == "unit-1.lock":
            raise m.WorkloadGateUnavailable("simulated unsupported lock")
        original(handle)
    monkeypatch.setattr(m, "_nonblocking_lock", refused)
    with pytest.raises(m.WorkloadGateUnavailable, match="unsupported"):
        with gate.hold("extraction", **OPT):
            pytest.fail("Partial locks should not authorize work.")
    monkeypatch.setattr(m, "_nonblocking_lock", original)
    with gate.hold("recovery", **OPT) as lease:
        lease.check()
    assert files(directory) == before


@pytest.mark.parametrize("mode", ["standard", "portable"])
def test_actual_import_export_inspect_restore_share_explicit_conservative_gate(tmp_path, mode, monkeypatch):
    p, review, source, execution, draft = fixture(tmp_path, mode)
    runtime = p.run.runtime
    gate = m.RuntimeWorkloadGate.create(runtime, **OPT)
    original = p.path.read_bytes(), source.read_bytes()
    before = files(execution.owned.path), set(p.run.directory.iterdir()), files(runtime.checked_path("logs"))
    # An explicitly provided gate must refuse before target or receipt allocation.
    with gate.hold("transfer", **OPT):
        with pytest.raises(m.WorkloadBusyError):
            execution.execute(draft, confirmed=True, resource_gate=gate)
        with pytest.raises(m.WorkloadBusyError):
            exports.export_generated_library(p, "csv", resource_gate=gate, **OPT)
    assert (files(execution.owned.path), set(p.run.directory.iterdir()), files(runtime.checked_path("logs"))) == before
    assert not execution._attempted and execution.recovery_receipt is None

    # Confirm actual synchronous module lifetimes retain the common lock
    # while their existing transaction/receipt logic executes.
    seen = []
    original_execute = execution._execute_once
    def observed_execute(*args, **kwargs):
        with pytest.raises(m.WorkloadBusyError):
            with gate.hold("download", **OPT):
                pytest.fail("Import did not hold shared admission.")
        seen.append("import")
        return original_execute(*args, **kwargs)
    monkeypatch.setattr(execution, "_execute_once", observed_execute)
    execution.execute(draft, confirmed=True, resource_gate=gate)
    anchor = execution.recovery_receipt.anchor_path
    original_inspect = recovery._inspect_locked
    def observed_inspection(*args, **kwargs):
        with pytest.raises(m.WorkloadBusyError):
            with gate.hold("export", **OPT):
                pytest.fail("Recovery did not hold shared admission.")
        seen.append("recovery")
        return original_inspect(*args, **kwargs)
    monkeypatch.setattr(recovery, "_inspect_locked", observed_inspection)
    report = recovery.inspect_interrupted_import(runtime, anchor, resource_gate=gate, **STOPPED)
    fingerprint = report["backup_restore_evidence_sha256"]
    before = files(execution.owned.path), set(p.run.directory.iterdir()), files(runtime.checked_path("logs"))
    with gate.hold("extraction", **OPT):
        with pytest.raises(m.WorkloadBusyError):
            recovery.inspect_interrupted_import(runtime, anchor, resource_gate=gate, **STOPPED)
        with pytest.raises(m.WorkloadBusyError):
            recovery.restore_generated_import_backup(runtime, anchor, fingerprint, resource_gate=gate, **STOPPED)
        with pytest.raises(m.WorkloadBusyError):
            exports.export_generated_library(p, "csv", resource_gate=gate, **OPT)
    assert (files(execution.owned.path), set(p.run.directory.iterdir()), files(runtime.checked_path("logs"))) == before
    output, restored_receipt = recovery.restore_generated_import_backup(
        runtime, anchor, fingerprint, resource_gate=gate, **STOPPED)
    original_source = exports._source
    def observed_source(*args, **kwargs):
        with pytest.raises(m.WorkloadBusyError):
            with gate.hold("import", **OPT):
                pytest.fail("Export did not hold shared admission.")
        seen.append("export")
        return original_source(*args, **kwargs)
    monkeypatch.setattr(exports, "_source", observed_source)
    result, exported_receipt = exports.export_generated_library(p, "csv", resource_gate=gate, **OPT)
    assert recovery.verify_generated_import_backup_copy(runtime, restored_receipt)["size"] == output.stat().st_size
    assert exports.verify_generated_export(runtime, exported_receipt)["result"]["file_path"] == result.file_path
    assert "import" in seen and seen.count("recovery") == 2 and "export" in seen
    assert (p.path.read_bytes(), source.read_bytes()) == original
    with gate.hold("verification", **OPT) as lease:
        lease.check()
    execution.cleanup()
    review.cleanup()
