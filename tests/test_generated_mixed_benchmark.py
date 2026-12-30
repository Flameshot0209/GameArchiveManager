"""Actual new generated MainWindow, process load, UI intervals and CSV export."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("mode,profile", [("standard", "conservative"), ("portable", "balanced")])
def test_actual_mixed_ui_benchmark(tmp_path, mode, profile):
    target = tmp_path.resolve(strict=True) / "mixed runtime"
    command = [sys.executable, "-B", "-m", "game_archive_manager.library.generated_mixed_benchmark",
               "--target", str(target), "--mode", mode, "--profile", profile, "--mib", "1", "--jobs", "5",
               "--development-mode", "--confirm-new-generated-runtime"]
    proc = subprocess.run(command, env=dict(os.environ, QT_QPA_PLATFORM="offscreen"),
                          capture_output=True, text=True, timeout=180)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    report = json.loads(proc.stdout.strip().splitlines()[-1])
    assert report["status"] == "passed" and report["jobs_verified"] == 5
    assert report["source_unchanged"] and report["sample_library_unchanged"]
    assert report["component_intervals_within_policy"] and report["export"]["versions"] == 3
    assert report["event_loop_lateness_ms"]["samples"] >= 20
    assert len(report["actual_navigation_elapsed_ms"]) == 3
    path, = target.rglob("mixed-ui-benchmark.json")
    assert json.loads(path.read_text()) == report
    assert str(target).replace("\\", "\\\\") not in path.read_text()


def test_ui_quantiles_and_confirmation(tmp_path):
    from game_archive_manager.library.generated_mixed_benchmark import _quantiles, run_mixed_benchmark
    assert _quantiles([1,2,3,4]) == {"samples":4,"p50":2,"p95":4,"p99":4,"max":4}
    root = tmp_path.resolve(strict=True) / "refused"
    with pytest.raises(PermissionError):
        run_mixed_benchmark(root,"portable","balanced",development_mode=True)
    assert not root.exists()
