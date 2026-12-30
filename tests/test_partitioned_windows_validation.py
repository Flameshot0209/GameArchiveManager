"""Evidence-runner regressions; only tiny synthetic pytest files are created."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/windows/run_partitioned_tests.py"
SPEC = importlib.util.spec_from_file_location("gam_partitioned_runner", SCRIPT)
runner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(runner)


def test_partition_plan_preserves_exact_collection_and_isolates_native_modules():
    nodes = ["tests/test_a.py::test_one", "tests/test_a.py::test_two",
             "tests/test_b.py::test_case[1]", "tests/test_dual_engine_controller.py::test_native",
             "tests/test_dual_engine_queue_session.py::test_session", "tests/test_dual_linked_queue_handoff.py::test_handoff"]
    groups, modules = runner.partitions(nodes, size=1)
    assert len(groups) == 5
    actual = [node for paths in groups.values() for path in paths for node in modules[path]]
    assert runner.equal_collection(nodes, actual)
    assert not runner.equal_collection(nodes, actual[:-1])
    assert not runner.equal_collection(nodes, actual + actual[:1])
    assert ["tests/test_dual_engine_controller.py"] in groups.values()
    assert ["tests/test_dual_engine_queue_session.py"] in groups.values()
    assert ["tests/test_dual_linked_queue_handoff.py"] in groups.values()
    with pytest.raises(ValueError):
        runner.partitions(nodes + nodes[:1])
    with pytest.raises(ValueError):
        runner.partitions(["outside.py::test_bad"])


@pytest.mark.parametrize("expression,expected", [("True", 0), ("False", 1)])
def test_runner_keeps_collection_and_reports_failure_without_retry(tmp_path, expression, expected):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_first.py").write_text("def test_first():\n    assert True\n", encoding="utf-8")
    (tests / "test_second.py").write_text(f"def test_second():\n    assert {expression}\n", encoding="utf-8")
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    env = dict(os.environ, PYTEST_ADDOPTS="", PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
    result = subprocess.run([sys.executable, "-B", str(SCRIPT), "--run-root", str(evidence),
                             "--workers", "1", "--timeout-seconds", "45"], cwd=tmp_path,
                            env=env, capture_output=True, text=True, timeout=110)
    assert result.returncode == expected, result.stdout + result.stderr
    report = json.loads((evidence / "final.json").read_text(encoding="utf-8"))
    assert report["complete_collection"] == 2 and report["partitions"] == 1
    assert report["junit_including_subtests"] == {"tests": 2, "failures": expected, "errors": 0, "skipped": 0}
    assert report["success"] == (expected == 0)
    assert (evidence / "group-01" / "pytest.log").is_file()
