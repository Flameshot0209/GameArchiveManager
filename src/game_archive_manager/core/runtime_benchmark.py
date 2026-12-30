"""Explicit generated-only workload benchmark, never a production/media test.

Each measured job is a separate interpreter holding the original runtime gate
for its actual operation. Shared generated input is immutable by convention
and independently revalidated. No external network, game data, cleanup,
installer activation, or automatic choice of resource profile.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, closing
from dataclasses import asdict
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
import argparse
import json
from math import isfinite
import os
from pathlib import Path
import random
import shutil
import sqlite3
import subprocess
import sys
from threading import Thread
from time import monotonic, monotonic_ns, process_time, sleep
from zipfile import ZIP_DEFLATED, ZipFile

from .runtime_child import runtime_module_command
from .runtime_root import RuntimeConfig, RuntimeRoot, _directory
from .runtime_run import RuntimeFixtureRun
from .runtime_owned_directory import RuntimeOwnedDirectory
from .runtime_workload_gate import RuntimeWorkloadGate, WorkloadBusyError, workload_weight
from .runtime_telemetry import ProcessTreeMonitor, machine_context

_DEV = {"development_mode": True, "confirmed": True}
_MIB = 1024 * 1024
_KINDS = ("download", "transfer", "verification", "indexing", "extraction")
_WORK = "gam-benchmark-work-"
_REPORT = "gam-benchmark-report-"
_MAX_JOBS = 8
_MAX_MIB = 64
_MAX_WAIT = 300
_MAX_CHILD = 600


def _bounds(mib, jobs, seed):
    if (type(mib) is not int or not 1 <= mib <= _MAX_MIB
            or type(jobs) is not int or not 1 <= jobs <= _MAX_JOBS
            or type(seed) is not int or not 0 <= seed <= 2**32 - 1):
        raise ValueError("Generated workload requires 1–64 MiB, 1–8 jobs and a bounded integer seed.")


def _disk(parent):
    return int(shutil.disk_usage(parent).free)


def _allocated(run, prefix):
    return RuntimeOwnedDirectory.create(run, prefix, **_DEV)


def _descriptor(owned):
    return {"directory": owned.path.name, "identity": list(owned.identity)}


def _open_owned(run, value, prefix):
    if (type(value) is not dict or set(value) != {"directory", "identity"}
            or type(value["directory"]) is not str or Path(value["directory"]).name != value["directory"]
            or type(value["identity"]) is not list or len(value["identity"]) != 2
            or any(type(x) is not int or x < 0 for x in value["identity"])):
        raise ValueError("Invalid generated benchmark directory evidence.")
    owned = RuntimeOwnedDirectory(run, run.directory / value["directory"], prefix, tuple(value["identity"]))
    owned.checked_directory()
    return owned


@contextmanager
def _read(owned, name, identity):
    identity = tuple(identity)
    path = owned.checked_file(name, identity)
    with path.open("rb") as stream:
        info = os.fstat(stream.fileno())
        if (info.st_dev, info.st_ino) != identity:
            raise ValueError("Generated input changed before read.")
        yield stream
        after = os.fstat(stream.fileno())
        if (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns) != (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError("Generated input changed during read.")
    owned.checked_file(name, identity)


@contextmanager
def _new(owned, name):
    path = owned.file_path(name)
    with path.open("xb") as stream:
        info = os.fstat(stream.fileno())
        identity = (info.st_dev, info.st_ino)
        yield stream, identity
        stream.flush()
        os.fsync(stream.fileno())
    owned.checked_file(name, identity)


def _copy(source, target, size):
    digest = sha256()
    count = 0
    while True:
        block = source.read(min(_MIB, size - count + 1))
        if not block:
            break
        count += len(block)
        if count > size:
            raise ValueError("Generated stream exceeded its declared bound.")
        digest.update(block)
        if target is not None:
            target.write(block)
    if count != size:
        raise ValueError("Generated stream length differs.")
    return digest.hexdigest()


def _hash(owned, name, identity, size):
    with _read(owned, name, identity) as stream:
        return _copy(stream, None, size)


def _prepare(run, size, seed):
    owned = _allocated(run, _WORK)
    rng = random.Random(seed)
    digest = sha256()
    start = monotonic()
    with _new(owned, "source.bin") as (stream, source_id):
        for _ in range(size // _MIB):
            block = rng.randbytes(_MIB)
            stream.write(block)
            digest.update(block)
    generated = monotonic() - start
    start = monotonic()
    with _read(owned, "source.bin", source_id) as source:
        with _new(owned, "source.zip") as (target, zip_id):
            with ZipFile(target, "w", compression=ZIP_DEFLATED, compresslevel=1) as archive:
                with archive.open("fixture.bin", "w") as member:
                    if _copy(source, member, size) != digest.hexdigest():
                        raise ValueError("Generated benchmark source changed.")
    zip_size = owned.checked_file("source.zip", zip_id).stat().st_size
    return owned, {"source_id": list(source_id), "zip_id": list(zip_id), "zip_size": zip_size,
                   "digest": digest.hexdigest(), "zip_digest": _hash(owned, "source.zip", zip_id, zip_size)}, {
                       "generate_seconds": generated, "compress_seconds": monotonic() - start,
                       "compressed_bytes": zip_size}


def _download(source, source_id, output, size):
    errors = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path != "/fixture":
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(size))
            self.end_headers()
            try:
                with _read(source, "source.bin", source_id) as stream:
                    _copy(stream, self.wfile, size)
            except Exception as exc:
                errors.append(exc)

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=False)
        thread.start()
        try:
            connection = HTTPConnection("127.0.0.1", server.server_port, timeout=30)
            try:
                connection.request("GET", "/fixture")
                with connection.getresponse() as response:
                    if response.status != 200 or response.getheader("Content-Length") != str(size):
                        raise ValueError("Unexpected generated loopback HTTP response.")
                    digest = _copy(response, output, size)
            finally:
                connection.close()
        finally:
            server.shutdown()
            thread.join()
        if errors:
            raise ValueError("Generated loopback source could not be validated.") from errors[0]
        return digest


def _index_rows(source, identity, size):
    with _read(source, "source.bin", identity) as stream:
        for index in range(size // _MIB):
            block = stream.read(_MIB)
            if len(block) != _MIB:
                raise ValueError("Generated index input truncated.")
            yield index, len(block), sha256(block).hexdigest()
        if stream.read(1):
            raise ValueError("Generated index input exceeded bound.")


def _index(source, metadata, owned, size):
    path, identity = owned.create_file("index.sqlite")
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE chunks (ordinal INTEGER PRIMARY KEY, bytes INTEGER NOT NULL, digest TEXT NOT NULL)")
        db.executemany("INSERT INTO chunks VALUES (?,?,?)", _index_rows(source, metadata["source_id"], size))
        db.commit()
    owned.checked_file("index.sqlite", identity)
    return identity


def _validate_index(source, metadata, owned, identity, size):
    path = owned.checked_file("index.sqlite", tuple(identity))
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Generated index integrity check failed.")
        rows = db.execute("SELECT ordinal, bytes, digest FROM chunks ORDER BY ordinal").fetchall()
    if rows != list(_index_rows(source, metadata["source_id"], size)):
        raise ValueError("Generated index contents differ from independently read input.")
    owned.checked_file("index.sqlite", tuple(identity))


def _operation(kind, source, metadata, owned, size):
    source_id = metadata["source_id"]
    if kind == "verification":
        return _hash(source, "source.bin", source_id, size), None
    if kind == "indexing":
        identity = _index(source, metadata, owned, size)
        _validate_index(source, metadata, owned, identity, size)
        return _hash(source, "source.bin", source_id, size), identity
    with _new(owned, "output.bin") as (output, identity):
        if kind == "download":
            digest = _download(source, source_id, output, size)
        elif kind == "transfer":
            with _read(source, "source.bin", source_id) as stream:
                digest = _copy(stream, output, size)
        elif kind == "extraction":
            with _read(source, "source.zip", metadata["zip_id"]) as stream:
                with ZipFile(stream) as archive:
                    items = archive.infolist()
                    if len(items) != 1 or items[0].filename != "fixture.bin" or items[0].file_size != size:
                        raise ValueError("Unexpected generated archive membership.")
                    with archive.open(items[0]) as entry:
                        digest = _copy(entry, output, size)
        else:
            raise ValueError("Unknown generated benchmark workload.")
    return digest, identity


def _peak_rss():
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            class Counters(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                    (name, ctypes.c_size_t) for name in ("PeakWorkingSetSize", "WorkingSetSize",
                    "QuotaPeakPagedPoolUsage", "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                    "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]
            counters = Counters()
            counters.cb = ctypes.sizeof(counters)
            get_process = ctypes.windll.kernel32.GetCurrentProcess
            get_process.restype = wintypes.HANDLE
            query = ctypes.windll.psapi.GetProcessMemoryInfo
            query.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
            return int(counters.PeakWorkingSetSize) if query(get_process(), ctypes.byref(counters), counters.cb) else None
        import resource
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(peak if sys.platform == "darwin" else peak * 1024)
    except (AttributeError, ImportError, OSError):
        return None


def _worker(request):
    run = RuntimeFixtureRun.reopen(request["run_receipt"], development_mode=True)
    gate = run.open_workload_gate(request["gate_receipt"])
    source = _open_owned(run, request["source"], _WORK)
    owned = _open_owned(run, request["output"], _WORK)
    metadata, size, kind = request["metadata"], request["size"], request["kind"]
    if (type(size) is not int or size % _MIB or not _MIB <= size <= _MAX_MIB * _MIB
            or kind not in _KINDS or source.path == owned.path):
        raise ValueError("Invalid generated workload request.")
    waiting = monotonic_ns()
    deadline = monotonic() + _MAX_WAIT
    while True:
        try:
            with gate.hold(kind, **_DEV) as lease:
                start = monotonic_ns()
                cpu = process_time()
                digest, identity = _operation(kind, source, metadata, owned, size)
                lease.check()
                finish = monotonic_ns()
                cpu_seconds = process_time() - cpu
                break
        except WorkloadBusyError:
            if monotonic() >= deadline:
                raise TimeoutError("Generated workload admission deadline expired.")
            sleep(0.05)
    if digest != metadata["digest"]:
        raise ValueError("Generated worker reported mismatched source.")
    return {"job": request["job"], "kind": kind, "sha256": digest, "bytes": size,
            "identity": None if identity is None else list(identity), "start_ns": start,
            "finish_ns": finish, "wait_seconds": (start - waiting) / 1e9,
            "cpu_seconds": cpu_seconds, "peak_worker_rss_bytes": _peak_rss(), "pid": os.getpid()}


def _execute_child(request):
    program, args = runtime_module_command("game_archive_manager.core.runtime_benchmark", ["--worker"])
    result = subprocess.run([program, *args],
                            input=json.dumps(request), capture_output=True, text=True, timeout=_MAX_CHILD)
    if result.returncode != 0:
        raise RuntimeError("Generated benchmark worker failed.")
    return json.loads(result.stdout)


def _validate_result(result, request, owned, source):
    size, kind, meta = request["size"], request["kind"], request["metadata"]
    if (type(result) is not dict or (result.get("job"), result.get("kind"), result.get("bytes"),
                                    result.get("sha256")) != (request["job"], kind, size, meta["digest"])):
        raise ValueError("Generated worker evidence did not match its request.")
    start, finish = result["start_ns"], result["finish_ns"]
    peak = result["peak_worker_rss_bytes"]
    if (type(start) is not int or type(finish) is not int or not 0 < start < finish <= monotonic_ns()
            or type(result["pid"]) is not int or result["pid"] <= 0
            or any(type(result[key]) not in (int, float) or not isfinite(result[key]) or result[key] < 0
                   for key in ("wait_seconds", "cpu_seconds"))
            or (peak is not None and (type(peak) is not int or peak <= 0))):
        raise ValueError("Invalid measured worker interval.")
    observed_names = {entry.name for entry in owned.checked_directory().iterdir()}
    if kind == "verification":
        if result["identity"] is not None or observed_names:
            raise ValueError("Verification unexpectedly wrote output.")
    elif kind == "indexing":
        if observed_names != {"index.sqlite"}:
            raise ValueError("Unexpected generated index output.")
        _validate_index(source, meta, owned, result["identity"], size)
    else:
        if observed_names != {"output.bin"} or _hash(owned, "output.bin", result["identity"], size) != meta["digest"]:
            raise ValueError("Independently verified generated output differs.")
    wall = (finish - start) / 1e9
    return {key: result[key] for key in ("job", "kind", "bytes", "start_ns", "finish_ns",
                "wait_seconds", "cpu_seconds", "peak_worker_rss_bytes", "pid")} | {
                    "wall_seconds": wall, "primary_mib_per_second": (size / _MIB) / wall,
                    "sha256": meta["digest"]}


def _observed(rows):
    events = []
    for row in rows:
        weight = workload_weight(row["kind"])
        events.extend([(row["start_ns"], 1, weight), (row["finish_ns"], -1, -weight)])
    tasks = units = max_tasks = max_units = 0
    for _, delta, change in sorted(events):
        tasks += delta
        units += change
        max_tasks = max(max_tasks, tasks)
        max_units = max(max_units, units)
    return max_tasks, max_units


def run_benchmark(target, mode, profile, *, mib=4, jobs=5, seed=20261221,
                  development_mode=False, confirmed=False):
    if development_mode is not True or confirmed is not True:
        raise PermissionError("Explicit new generated benchmark runtime and confirmation required.")
    config = RuntimeConfig(mode, profile)
    _bounds(mib, jobs, seed)
    target = Path(target)
    if not target.is_absolute() or not target.name:
        raise ValueError("Explicit new absolute benchmark runtime directory required.")
    _directory(target.parent)
    # Source + ZIP + bounded outputs + SQLite/metadata, with extra headroom.
    before = _disk(target.parent)
    size = mib * _MIB
    required = (jobs + 4) * size + 64 * _MIB
    if before < required:
        raise OSError("Insufficient observed caller-available headroom for generated benchmark.")
    with ProcessTreeMonitor(target.parent) as monitor:
        runtime = RuntimeRoot.create(target, config, **_DEV)
        gate = RuntimeWorkloadGate.create(runtime, **_DEV)
        run = RuntimeFixtureRun.create(runtime, resource_gate=gate, **_DEV)
        evidence = _allocated(run, _REPORT)
        receipts = {"run_receipt": run.receipt(), "gate_receipt": gate.receipt()}
        with _new(evidence, "private-receipts.json") as (stream, _):
            stream.write(json.dumps(receipts).encode("ascii"))
        source, metadata, preparation = _prepare(run, size, seed)
        outputs = [_allocated(run, _WORK) for _ in range(jobs)]
        requests = [receipts | {"source": _descriptor(source), "output": _descriptor(owned), "metadata": metadata,
                                "size": size, "job": index, "kind": _KINDS[index % len(_KINDS)]}
                    for index, owned in enumerate(outputs)]
        started = monotonic()
        verified, errors = [], []
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            futures = [pool.submit(_execute_child, request) for request in requests]
            for i, future in enumerate(futures):
                try:
                    verified.append(_validate_result(future.result(), requests[i], outputs[i], source))
                except Exception as exc:
                    errors.append({"job": i, "error": type(exc).__name__})
        wall = monotonic() - started
        try:
            source_ok = (_hash(source, "source.bin", metadata["source_id"], size) == metadata["digest"]
                         and _hash(source, "source.zip", metadata["zip_id"], metadata["zip_size"]) == metadata["zip_digest"])
        except (ValueError, OSError):
            source_ok = False
        unique_processes = len({row["pid"] for row in verified}) == len(verified)
        if not unique_processes:
            errors.append({"error": "DuplicateWorkerProcess"})
        max_tasks, max_units = _observed(verified)
        policy = gate.policy
        limits_ok = max_tasks <= policy.max_tasks and max_units <= policy.resource_units
    report = {"version": 1, "status": "passed" if not errors and source_ok and limits_ok else "failed",
              "scope": "generated component benchmark; not full installed-app or physical USB qualification",
              "machine": machine_context(target.parent), "sampled_telemetry": monitor.report(),
              "mode": mode, "profile": profile, "policy": asdict(policy),
              "jobs_requested": jobs, "jobs_verified": len(verified), "mib_per_job": mib, "seed": seed,
              "elapsed_seconds": wall, "preparation": preparation, "jobs": verified, "errors": errors,
              "source_unchanged": source_ok, "observed_max_active_tasks": max_tasks,
              "observed_max_resource_units": max_units, "observed_intervals_within_policy": limits_ok,
              "free_bytes_before": before, "free_bytes_after": _disk(runtime.root)}
    run.require_workload_gate(gate)
    with _new(evidence, "benchmark.json") as (stream, identity):
        stream.write((json.dumps(report, sort_keys=True, indent=2) + "\n").encode("ascii"))
    return report, evidence.checked_file("benchmark.json", identity)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--development-mode", action="store_true")
    parser.add_argument("--confirm-new-generated-runtime", action="store_true")
    parser.add_argument("--target", type=Path)
    parser.add_argument("--mode", choices=("standard", "portable"))
    parser.add_argument("--profile", choices=("conservative", "balanced", "performance"))
    parser.add_argument("--mib", type=int, default=4)
    parser.add_argument("--jobs", type=int, default=5)
    parser.add_argument("--seed", type=int, default=20261221)
    args = parser.parse_args(argv)
    if args.worker:
        raw = sys.stdin.read(65537)
        if len(raw) > 65536:
            parser.error("Generated benchmark worker request exceeds bound.")
        request = json.loads(raw)
        print(json.dumps(_worker(request)))
        return 0
    if args.target is None or args.mode is None or args.profile is None:
        parser.error("Choose an explicit new target, mode and profile.")
    report, _ = run_benchmark(args.target, args.mode, args.profile, mib=args.mib,
                            jobs=args.jobs, seed=args.seed, development_mode=args.development_mode,
                            confirmed=args.confirm_new_generated_runtime)
    print(json.dumps(report, sort_keys=True))
    return 0 if report["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
