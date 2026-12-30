"""Generated workload qualification; no real files or external network."""
import json
from pathlib import Path

import pytest

from game_archive_manager.core import runtime_benchmark as m

DEV = {"development_mode": True, "confirmed": True}


@pytest.mark.parametrize("mode,profile", [("standard", "conservative"),
    ("portable", "balanced"), ("portable", "performance")])
def test_generated_volume_benchmark(tmp_path, mode, profile):
    parent = tmp_path.resolve(strict=True)
    target = parent / "new benchmark runtime"
    report, path = m.run_benchmark(target, mode, profile, mib=1, jobs=5, seed=42, **DEV)
    assert report["status"] == "passed" and report["jobs_verified"] == 5
    assert report["source_unchanged"] and report["observed_intervals_within_policy"]
    assert report["observed_max_active_tasks"] <= report["policy"]["max_tasks"]
    assert report["observed_max_resource_units"] <= report["policy"]["resource_units"]
    assert {job["kind"] for job in report["jobs"]} == set(m._KINDS)
    assert len({job["pid"] for job in report["jobs"]}) == 5
    assert all(job["primary_mib_per_second"] > 0 for job in report["jobs"])
    assert path.is_relative_to(target) and json.loads(path.read_text()) == report
    assert str(parent) not in path.read_text() and str(parent).replace("\\", "\\\\") not in path.read_text()
    assert len(list(target.rglob("private-receipts.json"))) == 1
    original = path.read_bytes()
    with pytest.raises(FileExistsError):
        m.run_benchmark(target, mode, profile, mib=1, jobs=1, **DEV)
    assert path.read_bytes() == original


@pytest.mark.parametrize("kwargs", [{"mib": 0}, {"mib": 65}, {"jobs": 9}, {"jobs": True}, {"seed": -1}])
def test_benchmark_rejects_bounds_before_allocation(tmp_path, kwargs):
    target = tmp_path.resolve(strict=True) / "refused"
    with pytest.raises(ValueError):
        m.run_benchmark(target, "portable", "balanced", **kwargs, **DEV)
    assert not target.exists()


def test_benchmark_requires_consent_and_headroom(tmp_path, monkeypatch):
    target = tmp_path.resolve(strict=True) / "refused"
    with pytest.raises(PermissionError):
        m.run_benchmark(target, "portable", "balanced", development_mode=True)
    monkeypatch.setattr(m, "_disk", lambda _: 0)
    with pytest.raises(OSError, match="headroom"):
        m.run_benchmark(target, "portable", "balanced", **DEV)
    assert not target.exists()


def test_independent_parent_verification_refuses_tampered_evidence(tmp_path, monkeypatch):
    target = tmp_path.resolve(strict=True) / "tamper"
    original = m._execute_child
    def mismatch(request):
        result = original(request)
        result["sha256"] = "0" * 64
        return result
    monkeypatch.setattr(m, "_execute_child", mismatch)
    report, path = m.run_benchmark(target, "portable", "conservative", mib=1, jobs=1, **DEV)
    assert report["status"] == "failed" and report["jobs_verified"] == 0
    assert report["errors"] == [{"job": 0, "error": "ValueError"}]
    assert path.exists() and list(target.rglob("output.bin"))
