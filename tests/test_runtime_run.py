"""Explicit generated runtime scope; no host fallback or migration."""
import json

import pytest

from game_archive_manager.core.runtime_root import RuntimeConfig, RuntimeRoot
from game_archive_manager.core.runtime_run import RuntimeFixtureRun, checked_run
from game_archive_manager.library.manual_decision_demo import create_demo

DEV = {"development_mode": True}
CONFIRM = {"confirmed": True}


def create(tmp_path):
    return RuntimeRoot.create(tmp_path.resolve() / "GAM Runtime", RuntimeConfig("portable", "conservative"),
                              **DEV, **CONFIRM)


def test_exact_run_receipt_reopen_and_allowed_children(tmp_path):
    runtime = create(tmp_path)
    with pytest.raises(PermissionError):
        RuntimeFixtureRun.create(runtime, **DEV)
    run = RuntimeFixtureRun.create(runtime, **DEV, **CONFIRM)
    other = RuntimeFixtureRun.create(runtime, **DEV, **CONFIRM)
    assert run.directory != other.directory
    manual = run.new_directory("gam-manual-review-demo-")
    decision = run.new_directory("gam-decision-fixture-")
    browser = run.new_directory("gam-native-browser-fixture-")
    nested = manual / "gam-job-fixture-generated"
    nested.mkdir()
    reopened = RuntimeFixtureRun.reopen(run.receipt(), **DEV)
    assert reopened.digest() == run.digest()
    assert reopened.require_directory(decision, "gam-decision-fixture-") == decision
    assert reopened.require_directory(browser, "gam-native-browser-fixture-") == browser
    assert reopened.require_directory(nested, "gam-job-fixture-", parent=manual) == nested
    with pytest.raises(ValueError):
        other.require_directory(decision, "gam-decision-fixture-")
    with pytest.raises(ValueError):
        run.new_directory("../escape")
    with pytest.raises(ValueError):
        run.require_directory(nested, "gam-job-fixture-", parent=decision)
    with pytest.raises(ValueError):
        checked_run(runtime)
    assert len(tuple(run.directory.iterdir())) == 3


@pytest.mark.parametrize("field,value", [("version", True), ("run", "../foreign"), ("identity", [0, 1]),
                                        ("mode", "standard"), ("runtime_id", "invalid")])
def test_invalid_receipts_refused_without_allocating(tmp_path, field, value):
    runtime = create(tmp_path)
    run = RuntimeFixtureRun.create(runtime, **DEV, **CONFIRM)
    receipt = json.loads(run.receipt())
    receipt[field] = value
    with pytest.raises((ValueError, OSError)):
        RuntimeFixtureRun.reopen(json.dumps(receipt, sort_keys=True, separators=(",", ":")), **DEV)
    assert tuple(runtime.checked_path("work").glob("gam-runtime-run-*")) == (run.directory,)
    assert not tuple(run.directory.iterdir())


def test_unavailable_or_substituted_run_refuses_manual_demo_without_fallback(tmp_path, monkeypatch):
    from game_archive_manager.library import manual_decision_demo, decision_journal
    runtime = create(tmp_path)
    run = RuntimeFixtureRun.create(runtime, **DEV, **CONFIRM)
    receipt = run.receipt()
    old = run.directory.with_name("retained-original")
    run.directory.rename(old)
    run.directory.mkdir()
    def fallback(**kwargs):
        pytest.fail("Host temporary directory allocation attempted")
    monkeypatch.setattr(manual_decision_demo, "mkdtemp", fallback)
    monkeypatch.setattr(decision_journal, "mkdtemp", fallback)
    with pytest.raises((ValueError, OSError)):
        create_demo(runtime_run=run, **DEV)
    with pytest.raises((ValueError, OSError)):
        RuntimeFixtureRun.reopen(receipt, **DEV)
    assert not tuple(run.directory.iterdir()) and not tuple(old.iterdir())
    run.directory.rmdir()
    old.rename(run.directory)
    demo = create_demo(runtime_run=run, **DEV)
    assert demo.library_path.parent.parent == run.directory
    assert demo.journal.path.parent.parent == run.directory
    assert demo.library_unchanged()


@pytest.mark.parametrize("mode", ["standard", "portable"])
def test_exact_workload_bound_run_refuses_downgrade_and_wrong_gate(tmp_path, mode):
    from game_archive_manager.core.runtime_workload_gate import RuntimeWorkloadGate, WorkloadBusyError
    from game_archive_manager.core.runtime_run import recovery_workload_admission
    runtime = RuntimeRoot.create(tmp_path / "runtime", RuntimeConfig(mode, "conservative"), **DEV, **CONFIRM)
    gate = RuntimeWorkloadGate.create(runtime, **DEV, **CONFIRM)
    run = RuntimeFixtureRun.create(runtime, resource_gate=gate, **DEV, **CONFIRM)
    receipt = run.receipt()
    reopened = RuntimeFixtureRun.reopen(receipt, **DEV)
    assert reopened.digest() == run.digest() and reopened.workload_sha256 == run.workload_sha256
    with pytest.raises(ValueError):
        reopened.open_workload_gate(None)
    with pytest.raises(ValueError):
        reopened.open_workload_gate(gate.receipt() + " ")
    exact = reopened.open_workload_gate(gate.receipt())
    with exact.hold("download", **DEV, **CONFIRM):
        with pytest.raises(WorkloadBusyError):
            with recovery_workload_admission(reopened, exact, **DEV):
                pytest.fail("Recovery bypassed gate.")
    with recovery_workload_admission(reopened, exact, **DEV) as lease:
        lease.check()
    data = json.loads(receipt)
    data["version"] = 1
    data.pop("workload_sha256")
    data.pop("binding_id")
    with pytest.raises(ValueError, match="Legacy receipt"):
        RuntimeFixtureRun.reopen(json.dumps(data, sort_keys=True, separators=(",", ":")), **DEV)
    other_runtime = RuntimeRoot.create(tmp_path / "other", RuntimeConfig(mode, "conservative"), **DEV, **CONFIRM)
    other = RuntimeWorkloadGate.create(other_runtime, **DEV, **CONFIRM)
    with pytest.raises(ValueError):
        reopened.require_workload_gate(other)
    # Missing and same-byte substituted markers are not adopted.
    marker = run.directory / ".gam-workload-binding.json"
    saved = marker.with_name("retained")
    marker.rename(saved)
    with pytest.raises((OSError, ValueError)):
        RuntimeFixtureRun.reopen(receipt, **DEV)
    marker.write_bytes(saved.read_bytes())
    with pytest.raises(ValueError):
        RuntimeFixtureRun.reopen(receipt, **DEV)
    assert saved.exists() and marker.exists()
    marker.unlink()
    saved.rename(marker)
    assert RuntimeFixtureRun.reopen(receipt, **DEV).open_workload_gate(gate.receipt()).receipt() == gate.receipt()
