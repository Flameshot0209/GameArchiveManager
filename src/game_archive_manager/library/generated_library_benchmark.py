"""Actual generated library import, recovery and export workload qualification.

This uses the real reviewed generated-library services, not surrogate SQLite
operations. The original generated sample and input remain unchanged.
The imported working copy and validated back-up copy are never adopted.
"""
import argparse
from contextlib import closing
import csv
from hashlib import sha256
import io
import json
from pathlib import Path
import sqlite3
from time import monotonic

from ..core.runtime_benchmark import _disk, _new, _peak_rss
from ..core.runtime_owned_directory import RuntimeOwnedDirectory
from ..core.runtime_root import RuntimeConfig, RuntimeRoot, _directory
from ..core.runtime_run import RuntimeFixtureRun
from ..core.runtime_workload_gate import RuntimeWorkloadGate
from ..core.runtime_telemetry import ProcessTreeMonitor, machine_context
from .generated_import_execution import GeneratedImportExecution, _logical_snapshot
from .generated_import_recovery import (inspect_interrupted_import, restore_generated_import_backup,
                                        verify_generated_import_backup_copy)
from .generated_import_review import GeneratedImportReviewStorage
from .generated_library_placement import GeneratedLibraryPlacement
from .generated_spreadsheet_export import export_generated_library, verify_generated_export
from .import_mapping import prepare_import

_DEV = {"development_mode": True, "confirmed": True}
_STOPPED = _DEV | {"writes_stopped": True}
_MAX_ROWS = 128


def _query(path, sql, args=()):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(sql, args).fetchall()


def run_library_benchmark(target, mode, profile, *, rows=16, development_mode=False, confirmed=False):
    if development_mode is not True or confirmed is not True:
        raise PermissionError("Explicit generated library workload benchmark required.")
    config = RuntimeConfig(mode, profile)
    if profile == "performance":
        raise ValueError("Performance is not qualified for the generated library workspace.")
    if type(rows) is not int or not 1 <= rows <= _MAX_ROWS:
        raise ValueError("Generated library benchmark requires 1–128 rows.")
    target = Path(target)
    if not target.is_absolute():
        raise ValueError("Explicit new absolute benchmark root required.")
    _directory(target.parent)
    before_space = _disk(target.parent)
    if before_space < 128 * 1024**2:
        raise OSError("Insufficient observed generated-library benchmark headroom.")
    with ProcessTreeMonitor(target.parent) as monitor:
        runtime = RuntimeRoot.create(target, config, **_DEV)
        gate = RuntimeWorkloadGate.create(runtime, **_DEV)
        run = RuntimeFixtureRun.create(runtime, resource_gate=gate, **_DEV)
        owned = RuntimeOwnedDirectory.create(run, "gam-benchmark-report-", **_DEV)
        with _new(owned, "private-receipts.json") as (stream, _):
            stream.write(json.dumps({"run_receipt": run.receipt(),
                                     "gate_receipt": gate.receipt()}).encode("ascii"))
        names = [f"Generated Benchmark Game {n:04d}" for n in range(rows)]
        raw = io.StringIO(newline="")
        writer = csv.writer(raw)
        writer.writerow(["Downloaded / Archived", "Game Title", "Preferred Platform", "Size Confidence",
                         "Linked Record", "Vimm's Search"])
        writer.writerows([("No", title, "PS3", "", "", "") for title in names])
        source_bytes = raw.getvalue().encode("utf-8")
        with _new(owned, "generated-input.csv") as (stream, source_identity):
            stream.write(source_bytes)
        source = owned.checked_file("generated-input.csv", source_identity)
        phases = {}
        start = monotonic()
        placement = GeneratedLibraryPlacement(run, resource_gate=gate, **_DEV)
        placement.create_sample(confirmed=True)
        original_bytes = placement.path.read_bytes()
        review = GeneratedImportReviewStorage(placement, **_DEV)
        plan = review.prepare(source)
        scope = GeneratedImportExecution(review, plan, **_DEV)
        draft = scope.create_draft(scope.plan)
        if [item.title_or_package for item in scope.plan.rows] != names:
            raise ValueError("Generated import plan differs from exact synthetic input.")
        for item in scope.plan.rows:
            draft.create_new(item.source_row)
        original_logical = _logical_snapshot(scope.target)
        phases["prepare_seconds"] = monotonic() - start
        start = monotonic()
        result, packages = scope.execute(draft, confirmed=True, resource_gate=gate)
        phases["import_seconds"] = monotonic() - start
        if packages is not None or result.created_games != rows or result.backup_path is None:
            raise ValueError("Generated import result count differs.")
        backup = Path(result.backup_path)
        if (_logical_snapshot(backup) != original_logical or _logical_snapshot(scope.target) == original_logical
                or _query(scope.target, "PRAGMA integrity_check") != [("ok",)]
                or _query(scope.target, "PRAGMA foreign_key_check") != []):
            raise ValueError("Generated import or pre-import backup integrity differs.")
        expected = [(title, "PS3") for title in names]
        actual = _query(scope.target, "SELECT g.title,v.platform FROM games g JOIN game_versions v "
                        "ON g.id=v.game_id WHERE g.title LIKE 'Generated Benchmark Game %' ORDER BY g.title")
        if actual != expected:
            raise ValueError("Independently queried imported game identities differ.")
        if _query(scope.target, "SELECT COUNT(*) FROM spreadsheet_import_rows WHERE source_file=?", (str(source),)) != [(rows,)]:
            raise ValueError("Generated source provenance count differs.")
        anchor = scope.recovery_receipt.anchor_path
        start = monotonic()
        inspection = inspect_interrupted_import(runtime, anchor, resource_gate=gate, **_STOPPED)
        phases["recovery_inspection_seconds"] = monotonic() - start
        if inspection["status"] != "committed" or not inspection["backup_restore_evidence_sha256"]:
            raise ValueError("Generated committed import did not independently classify.")
        start = monotonic()
        restored, receipt = restore_generated_import_backup(runtime, anchor,
            inspection["backup_restore_evidence_sha256"], resource_gate=gate, **_STOPPED)
        verification = verify_generated_import_backup_copy(runtime, receipt)
        phases["backup_copy_seconds"] = monotonic() - start
        if (verification["inspection_status"] != "committed" or restored.read_bytes() != backup.read_bytes()
                or _logical_snapshot(restored) != original_logical):
            raise ValueError("Generated independent backup copy differs.")
        exports = {}
        for kind in ("csv", "xlsx"):
            start = monotonic()
            result, locator = export_generated_library(placement, kind, resource_gate=gate, **_DEV)
            verified = verify_generated_export(runtime, locator)
            output = Path(result.file_path)
            opts = {"sheet_name": "Console Versions", "header_row": 1} if kind == "xlsx" else {}
            imported = prepare_import(output, **opts)
            phases[kind + "_export_seconds"] = monotonic() - start
            if (result.logical_games != 2 or result.console_versions != 3 or len(imported.rows) != 3
                    or {row.title_or_package for row in imported.rows} != {"Generated Adventure", "Generated Racing"}
                    or verified["result"]["file_path"] != str(output)):
                raise ValueError("Generated immutable source export differs.")
            exports[kind] = {"logical_games": result.logical_games, "console_versions": result.console_versions,
                             "bytes": output.stat().st_size, "sha256": sha256(output.read_bytes()).hexdigest()}
        source_unchanged = (placement.require_library().read_bytes() == original_bytes
                            and owned.checked_file("generated-input.csv", source_identity).read_bytes() == source_bytes)
        if not source_unchanged:
            raise ValueError("Original generated library or import source changed.")
        run.require_workload_gate(gate)
    report = {"version": 1, "status": "passed", "scope": "actual generated library services; not production import, UI or physical media test",
              "mode": mode, "profile": profile, "machine": machine_context(target.parent),
              "sampled_telemetry": monitor.report(), "source_rows": rows, "imported_games": len(actual),
              "import_source_sha256": sha256(source_bytes).hexdigest(), "source_unchanged": source_unchanged,
              "import_rows_per_second": rows / phases["import_seconds"], "recovery_status": inspection["status"],
              "backup_copy_verified": True, "exports": exports, "phases": phases,
              "peak_process_rss_bytes": _peak_rss(), "free_bytes_before": before_space,
              "free_bytes_after": _disk(runtime.root)}
    with _new(owned, "library-benchmark.json") as (stream, identity):
        stream.write((json.dumps(report, sort_keys=True, indent=2) + "\n").encode("ascii"))
    return report, owned.checked_file("library-benchmark.json", identity)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", type=Path, required=True)
    parser.add_argument("--mode", choices=("standard", "portable"), required=True)
    parser.add_argument("--profile", choices=("conservative", "balanced"), required=True)
    parser.add_argument("--rows", type=int, default=16)
    parser.add_argument("--development-mode", action="store_true", required=True)
    parser.add_argument("--confirm-new-generated-runtime", action="store_true", required=True)
    args = parser.parse_args(argv)
    report, _ = run_library_benchmark(args.target, args.mode, args.profile, rows=args.rows,
                                     development_mode=args.development_mode,
                                     confirmed=args.confirm_new_generated_runtime)
    print(json.dumps(report, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
