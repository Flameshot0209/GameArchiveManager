"""Run the complete pytest collection in isolated processes, preserving evidence.

The standard single-process acceptance runner remains available. This explicit
alternative avoids cross-module native Qt state, not individual test failures.
Every collected node must appear in exactly one partition; no retry or omission.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import xml.etree.ElementTree as ET


ISOLATED = frozenset({
    "test_generated_acquisition_workspace.py", "test_native_recovery_actions.py",
    "test_dual_linked_queue_panel.py",
    "test_dual_engine_controller.py", "test_dual_engine_queue_panel.py",
    "test_dual_linked_queue_controller.py", "test_fixture_qt_download.py",
    "test_fixture_qt_visible_review.py", "test_dual_linked_queue_session.py",
    "test_dual_engine_synthetic_extraction.py", "test_dual_engine_synthetic_transfer.py",
})


def partitions(nodeids, size=16):
    """Partition by exact pytest file; keep a file's full collection together."""
    if not nodeids or len(nodeids) != len(set(nodeids)) or size < 1:
        raise ValueError("Expected nonempty unique collected test IDs and positive group size")
    modules = defaultdict(list)
    for node in nodeids:
        path = node.split("::", 1)[0].replace("\\", "/")
        if not path.startswith("tests/") or not path.endswith(".py") or ".." in Path(path).parts:
            raise ValueError(f"Unexpected collected test location: {path}")
        modules[path].append(node)
    result, shared = {}, []
    for path in sorted(modules):
        if Path(path).name in ISOLATED:
            result[path.replace("/", "-").removesuffix(".py")] = [path]
        else:
            shared.append(path)
    for i in range(0, len(shared), size):
        # A native abort was observed when dual-engine worker tests followed
        # unrelated UI modules in one process. Keep these files independent;
        # do not change the grouping of the remaining collected files.
        ordinary = []
        for path in shared[i:i + size]:
            if Path(path).name.startswith(("test_dual_engine_", "test_dual_linked_")):
                result[path.replace("/", "-").removesuffix(".py")] = [path]
            else:
                ordinary.append(path)
        if ordinary:
            result[f"group-{i // size + 1:02d}"] = ordinary
    return result, dict(modules)


def record_collection(path, args):
    import pytest

    class Recorder:
        def pytest_collection_finish(self, session):
            path.write_text(json.dumps([item.nodeid for item in session.items]), encoding="utf-8")

    return int(pytest.main(args, plugins=[Recorder()]))


def equal_collection(expected, actual):
    return Counter(expected) == Counter(actual)


def xml_totals(path):
    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    if not suites:
        raise ValueError("No JUnit test suites recorded")
    return {key: sum(int(s.attrib.get(key, 0)) for s in suites)
            for key in ("tests", "failures", "errors", "skipped")}


def run_child(directory, args, timeout):
    directory.mkdir()
    record = directory / "collected.json"
    command = [sys.executable, "-B", "-X", "faulthandler", str(Path(__file__).resolve()),
               "--record-collection", str(record), "--", *args]
    env = dict(os.environ, PYTEST_ADDOPTS="", PYTHONDONTWRITEBYTECODE="1",
               XDG_CACHE_HOME=str(directory / "cache"))
    start = time.monotonic()
    with (directory / "pytest.log").open("wb") as log:
        child = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, env=env,
                                 start_new_session=os.name != "nt")
        try:
            code = child.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            # Only terminate this test worker and its descendants. Retain the
            # partial log and refuse to report the run as successful.
            if child.poll() is None:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/PID", str(child.pid), "/T", "/F"],
                                   stdout=log, stderr=subprocess.STDOUT, check=False)
                else:
                    os.killpg(child.pid, signal.SIGKILL)
            if child.poll() is None:
                child.kill()
            child.wait()
            code = "timeout"
    return code, round(time.monotonic() - start, 2), record


def run_suite(root, workers, timeout):
    if not root.is_dir() or any(root.iterdir()):
        raise ValueError("A new empty evidence directory is required")
    common = ["-q", "-ra", "-p", "no:cacheprovider"]
    code, _, record = run_child(root / "collection", [*common, "--collect-only"], timeout)
    if code != 0 or not record.is_file():
        raise RuntimeError(f"Complete suite collection failed ({code}); see collection/pytest.log")
    collected = json.loads(record.read_text(encoding="utf-8"))
    groups, modules = partitions(collected)
    (root / "partitions.json").write_text(json.dumps(groups, indent=2), encoding="utf-8")

    def execute(name, files):
        directory = root / name
        report = directory / "results.xml"
        expected = [node for filename in files for node in modules[filename]]
        code, seconds, actual_path = run_child(directory, [*common, "--basetemp",
            str(directory / "cases"), "--junitxml", str(report), *files], timeout)
        actual = json.loads(actual_path.read_text(encoding="utf-8")) if actual_path.is_file() else []
        totals = xml_totals(report) if report.is_file() else None
        success = (code == 0 and equal_collection(expected, actual) and totals is not None
                   and totals["tests"] >= len(expected) and totals["failures"] == totals["errors"] == 0
                   and totals["skipped"] < totals["tests"])
        return {"group": name, "exit": code, "seconds": seconds, "collected": len(actual),
                "expected": len(expected), "collection_matches": equal_collection(expected, actual),
                "success": success, "junit": totals}

    results = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(execute, name, files): name for name, files in groups.items()}
        for future in as_completed(futures):
            try:
                result = future.result()
            except Exception as error:
                result = {"group": futures[future], "success": False, "error": repr(error)}
            results.append(result)
            print(json.dumps(result), flush=True)
            (root / "summary.json").write_text(json.dumps(results, indent=2), encoding="utf-8")
    totals = {key: sum(r["junit"][key] for r in results if r.get("junit") is not None)
              for key in ("tests", "failures", "errors", "skipped")}
    success = (len(results) == len(groups) and all(r["success"] for r in results)
               and sum(r.get("collected", 0) for r in results) == len(collected))
    final = {"complete_collection": len(collected), "partitions": len(groups),
             "junit_including_subtests": totals, "success": success}
    (root / "final.json").write_text(json.dumps(final, indent=2), encoding="utf-8")
    print(json.dumps(final), flush=True)
    return 0 if success else 1


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if len(args) >= 3 and args[0] == "--record-collection" and args[2] == "--":
        return record_collection(Path(args[1]), args[3:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-root", required=True, type=Path)
    parser.add_argument("--workers", type=int, choices=(1, 2, 3), default=3)
    parser.add_argument("--timeout-seconds", type=int, default=1200)
    parsed = parser.parse_args(args)
    if parsed.timeout_seconds < 1:
        parser.error("Timeout must be positive")
    return run_suite(parsed.run_root.resolve(strict=True), parsed.workers, parsed.timeout_seconds)


if __name__ == "__main__":
    raise SystemExit(main())
