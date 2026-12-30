"""Sample actual child process and verify sanitized measured evidence."""
import json
import subprocess
import sys

from game_archive_manager.core.runtime_telemetry import ProcessTreeMonitor, machine_context


def test_actual_sampled_process_tree(tmp_path):
    root = tmp_path.resolve(strict=True)
    with ProcessTreeMonitor(root) as monitor:
        subprocess.run([sys.executable, "-B", "-c",
            "import time; payload=bytearray(4*1024*1024); time.sleep(0.8)"], check=True, timeout=15)
    report = monitor.report()
    assert report["sampling_interval_seconds"] == 0.10 and report["samples"] >= 2
    assert report["observed_process_count"] >= 2
    assert report["max_observed_simultaneous_processes"] >= 2
    assert report["peak_sampled_working_set_sum_bytes"] > 0
    assert report["minimum_observed_free_bytes"] > 0
    assert report["sampled_cpu_seconds_lower_bound"] >= 0
    context = machine_context(root)
    assert context["logical_cpus"] > 0 and context["python_version"]
    assert str(root).replace("\\", "\\\\") not in json.dumps({"machine": context, "sample": report})
