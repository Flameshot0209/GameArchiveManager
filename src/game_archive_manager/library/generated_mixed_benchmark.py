"""Opt-in actual generated main-window benchmark with shared process load.

One explicit runtime, its original common gate, actual library UI navigation
and CSV export alongside independently validated generated component workers.
No remote game or production data. Event-loop measurement is a sampled
responsiveness baseline, not human acceptance or a minimum hardware claim.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
from math import ceil
from pathlib import Path
from threading import Event, Thread
from time import monotonic

from PySide6.QtCore import QTimer, Qt
from PySide6.QtWidgets import QApplication

from ..app import MainWindow
from ..core import runtime_benchmark as components
from ..core.runtime_root import RuntimeConfig, RuntimeRoot, _directory
from ..core.runtime_run import RuntimeFixtureRun
from ..core.runtime_telemetry import ProcessTreeMonitor, machine_context
from ..core.runtime_workload_gate import RuntimeWorkloadGate, WorkloadBusyError
from .generated_spreadsheet_export import export_generated_library, verify_generated_export

_DEV = {"development_mode": True, "confirmed": True}
_INTERVAL_MS = 20
_MAX_EVENT_SECONDS = 600


def _quantiles(values):
    if not values:
        raise ValueError("No measured generated UI event-loop intervals.")
    ordered = sorted(values)
    def rank(q):
        return ordered[max(0, ceil(q * len(ordered)) - 1)]
    return {"samples": len(ordered), "p50": rank(.50), "p95": rank(.95),
            "p99": rank(.99), "max": ordered[-1]}


def run_mixed_benchmark(target, mode, profile, *, mib=4, jobs=5,
                        development_mode=False, confirmed=False):
    if development_mode is not True or confirmed is not True:
        raise PermissionError("Explicit new generated mixed UI benchmark required.")
    config = RuntimeConfig(mode, profile)
    if profile == "performance":
        raise ValueError("Performance is not qualified for the generated library workspace.")
    components._bounds(mib, jobs, 20261221)
    if mib > 16:
        raise ValueError("Mixed UI benchmark is bounded to 16 MiB per component job.")
    if QApplication.instance() is not None:
        raise ValueError("Use a fresh process for the generated mixed UI benchmark.")
    target = Path(target)
    if not target.is_absolute():
        raise ValueError("Explicit new absolute benchmark runtime required.")
    _directory(target.parent)
    size = mib * components._MIB
    if components._disk(target.parent) < (jobs + 4) * size + 128 * components._MIB:
        raise OSError("Insufficient observed generated mixed benchmark headroom.")

    app = QApplication([])
    with ProcessTreeMonitor(target.parent) as monitor:
        runtime = RuntimeRoot.create(target, config, **_DEV)
        gate = RuntimeWorkloadGate.create(runtime, **_DEV)
        run = RuntimeFixtureRun.create(runtime, resource_gate=gate, **_DEV)
        evidence = components._allocated(run, components._REPORT)
        receipts = {"run_receipt": run.receipt(), "gate_receipt": gate.receipt()}
        with components._new(evidence, "private-receipts.json") as (stream, _):
            stream.write(json.dumps(receipts).encode("ascii"))
        source, metadata, _ = components._prepare(run, size, 20261221)
        outputs = [components._allocated(run, components._WORK) for _ in range(jobs)]
        requests = [receipts | {"source": components._descriptor(source), "output": components._descriptor(owned),
                                "metadata": metadata, "size": size, "job": index,
                                "kind": components._KINDS[index % len(components._KINDS)]}
                    for index, owned in enumerate(outputs)]
        window = MainWindow(generated_library_runtime_run=run, generated_library_resource_gate=gate)
        panel = window.generated_library_view.connected_panel
        placement = window.generated_library_placement
        window.show()
        if not panel.create_development_library():
            raise RuntimeError("Actual generated library UI failed to create its sample.")
        original = placement.require_library().read_bytes()
        results, errors, intervals, navigation, blocked = [], [], [], [], []
        done = Event()
        export = []
        # Worker result collection happens in a separate Python thread so
        # the real Qt event loop remains free to run its timed UI actions.
        def workloads():
            try:
                with ThreadPoolExecutor(max_workers=jobs) as pool:
                    futures = [pool.submit(components._execute_child, req) for req in requests]
                    for index, future in enumerate(futures):
                        try:
                            results.append(components._validate_result(future.result(), requests[index],
                                                                       outputs[index], source))
                        except Exception as exc:
                            errors.append({"job": index, "error": type(exc).__name__})
            finally:
                done.set()

        started = monotonic()
        last = started
        timer = QTimer()
        timer.setTimerType(Qt.TimerType.PreciseTimer)
        timer.setInterval(_INTERVAL_MS)
        thread = Thread(target=workloads, name="gam-generated-mixed-workers", daemon=False)

        def tick():
            nonlocal last
            now = monotonic()
            if now - started > _MAX_EVENT_SECONDS:
                errors.append({"operation": "event_loop", "error": "DeadlineExceeded"})
                timer.stop()
                app.quit()
                return
            intervals.append(max(0., (now - last) * 1000 - _INTERVAL_MS))
            last = now
            # Exercise a real connected-library read/navigation while
            # workload processes run on this same runtime and gate.
            if len(navigation) < 3 and len(intervals) % 5 == 0:
                begin = monotonic()
                try:
                    if not panel.open_database(placement.path):
                        raise RuntimeError("Generated UI navigation refused.")
                    navigation.append((monotonic() - begin) * 1000)
                except Exception as exc:
                    errors.append({"operation": "navigation", "error": type(exc).__name__})
                    navigation.append((monotonic() - begin) * 1000)
            if not export and len(intervals) % 5 == 0 and not any(e.get("operation") == "export" for e in errors):
                begin = monotonic()
                try:
                    result, receipt = export_generated_library(placement, "csv", resource_gate=gate, **_DEV)
                    export.append((result, receipt, monotonic() - begin))
                except WorkloadBusyError:
                    blocked.append(monotonic() - begin)
                except Exception as exc:
                    errors.append({"operation": "export", "error": type(exc).__name__})
            if done.is_set() and len(intervals) >= 20 and (export or any(e.get("operation") == "export" for e in errors)):
                timer.stop()
                app.quit()

        timer.timeout.connect(tick)
        thread.start()
        timer.start()
        app.exec()
        if not done.is_set():
            # A close is not permission to discard a running workload.
            errors.append({"operation": "event_loop", "error": "ExitedBeforeCollection"})
            thread.join()
        thread.join()
        timer.stop()
        if not window.close():
            raise RuntimeError("Generated benchmark main window did not close cleanly.")
        source_ok = (components._hash(source, "source.bin", metadata["source_id"], size) == metadata["digest"]
                     and components._hash(source, "source.zip", metadata["zip_id"], metadata["zip_size"]) == metadata["zip_digest"])
        original_ok = placement.require_library().read_bytes() == original
        max_tasks, max_units = components._observed(results)
        limits = max_tasks <= gate.policy.max_tasks and max_units <= gate.policy.resource_units
        export_result = None
        if export:
            result, receipt, export_time = export[0]
            confirmed_export = verify_generated_export(runtime, receipt)
            output = Path(result.file_path)
            if confirmed_export["result"]["file_path"] != str(output) or result.console_versions != 3:
                raise ValueError("Actual mixed workload export failed independent verification.")
            export_result = {"seconds": export_time, "versions": result.console_versions,
                             "sha256": sha256(output.read_bytes()).hexdigest()}
        elapsed = monotonic() - started
    run.require_workload_gate(gate)
    report = {"version": 1, "status": "passed" if not errors and source_ok and original_ok and limits
                                                 and len(results) == jobs and export_result else "failed",
              "scope": "generated actual library UI and shared component workload; no physical media qualification",
              "mode": mode, "profile": profile, "jobs_requested": jobs, "jobs_verified": len(results),
              "observed_component_max_active_tasks": max_tasks, "observed_component_max_resource_units": max_units,
              "component_intervals_within_policy": limits, "source_unchanged": source_ok,
              "sample_library_unchanged": original_ok, "export": export_result, "busy_export_refusals": len(blocked),
              "event_loop_target_interval_ms": _INTERVAL_MS, "event_loop_lateness_ms": _quantiles(intervals),
              "actual_navigation_elapsed_ms": navigation, "elapsed_seconds": elapsed, "errors": errors,
              "machine": machine_context(target.parent), "sampled_telemetry": monitor.report()}
    with components._new(evidence, "mixed-ui-benchmark.json") as (stream, identity):
        stream.write((json.dumps(report, sort_keys=True, indent=2) + "\n").encode("ascii"))
    return report, evidence.checked_file("mixed-ui-benchmark.json", identity)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--mode", choices=("standard", "portable"), required=True)
    parser.add_argument("--profile", choices=("conservative", "balanced"), required=True)
    parser.add_argument("--mib", type=int, default=4)
    parser.add_argument("--jobs", type=int, default=5)
    parser.add_argument("--development-mode", action="store_true", required=True)
    parser.add_argument("--confirm-new-generated-runtime", action="store_true", required=True)
    args = parser.parse_args(argv)
    report, _ = run_mixed_benchmark(args.target, args.mode, args.profile, mib=args.mib, jobs=args.jobs,
                                    development_mode=args.development_mode, confirmed=args.confirm_new_generated_runtime)
    print(json.dumps(report,sort_keys=True))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
