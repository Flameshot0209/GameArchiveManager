"""Read-only, bounded sampled process-tree benchmark evidence.

Only descendants of this benchmark process are retained. No process names,
serial numbers, private paths or unrelated process data enter the report.
Sampling can miss short-lived children; working-set sums double-count shared
pages and OS I/O transfer counters are not physical disk-byte measurements.
"""
from dataclasses import dataclass
import os
from pathlib import Path
import platform
import shutil
import sys
from threading import Event, Thread
from time import monotonic

_INTERVAL = 0.10


@dataclass(frozen=True)
class ProcessRecord:
    pid: int
    parent: int
    birth: int
    rss: int | None
    cpu: float | None
    read: int | None
    written: int | None


def _descendants(parents, root):
    descendants = {root}
    while True:
        added = {pid for pid, parent in parents.items() if parent in descendants} - descendants
        if not added:
            return descendants
        descendants.update(added)


def _windows_tree(root):
    import ctypes as c
    from ctypes import wintypes as w

    class Entry(c.Structure):
        _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
                    ("th32DefaultHeapID", c.c_size_t), ("th32ModuleID", w.DWORD), ("cntThreads", w.DWORD),
                    ("th32ParentProcessID", w.DWORD), ("pcPriClassBase", w.LONG), ("dwFlags", w.DWORD),
                    ("szExeFile", w.WCHAR * 260)]

    class Memory(c.Structure):
        _fields_ = [("cb", w.DWORD), ("PageFaultCount", w.DWORD)] + [
            (name, c.c_size_t) for name in ("PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")]

    class IO(c.Structure):
        _fields_ = [(name, c.c_ulonglong) for name in ("ReadOperationCount", "WriteOperationCount",
            "OtherOperationCount", "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    k = c.windll.kernel32
    k.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
    k.CreateToolhelp32Snapshot.restype = w.HANDLE
    k.Process32FirstW.argtypes = k.Process32NextW.argtypes = [w.HANDLE, c.POINTER(Entry)]
    k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    k.OpenProcess.restype = w.HANDLE
    k.CloseHandle.argtypes = [w.HANDLE]
    k.GetProcessTimes.argtypes = [w.HANDLE, *([c.POINTER(w.FILETIME)] * 4)]
    k.GetProcessIoCounters.argtypes = [w.HANDLE, c.POINTER(IO)]
    query = c.windll.psapi.GetProcessMemoryInfo
    query.argtypes = [w.HANDLE, c.POINTER(Memory), w.DWORD]
    snapshot = k.CreateToolhelp32Snapshot(2, 0)
    if snapshot in (None, c.c_void_p(-1).value):
        raise OSError("Process observation unavailable.")
    parents = {}
    try:
        entry = Entry()
        entry.dwSize = c.sizeof(entry)
        found = k.Process32FirstW(snapshot, c.byref(entry))
        while found:
            parents[entry.th32ProcessID] = entry.th32ParentProcessID
            found = k.Process32NextW(snapshot, c.byref(entry))
    finally:
        k.CloseHandle(snapshot)

    def ticks(value):
        return (value.dwHighDateTime << 32) | value.dwLowDateTime

    records = []
    for pid in _descendants(parents, root):
        handle = k.OpenProcess(0x1000 | 0x0010, False, pid)
        if not handle:
            continue
        try:
            times = [w.FILETIME() for _ in range(4)]
            if not k.GetProcessTimes(handle, *(c.byref(x) for x in times)):
                continue  # No stable process-creation identity, so don't attribute counters.
            memory, io = Memory(), IO()
            memory.cb = c.sizeof(memory)
            rss = int(memory.WorkingSetSize) if query(handle, c.byref(memory), memory.cb) else None
            available = k.GetProcessIoCounters(handle, c.byref(io))
            records.append(ProcessRecord(pid, parents.get(pid, 0), ticks(times[0]), rss,
                (ticks(times[2]) + ticks(times[3])) / 10_000_000,
                int(io.ReadTransferCount) if available else None, int(io.WriteTransferCount) if available else None))
        finally:
            k.CloseHandle(handle)
    return records


def _linux_tree(root):
    parents, details = {}, {}
    for entry in Path("/proc").iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            pid = int(entry.name)
            raw = (entry / "stat").read_text()
            fields = raw[raw.rfind(")") + 2:].split()
            parent = int(fields[1])
            parents[pid] = parent
            details[pid] = fields
        except (OSError, ValueError, IndexError):
            continue
    hz = os.sysconf("SC_CLK_TCK")
    page = os.sysconf("SC_PAGE_SIZE")
    records = []
    for pid in _descendants(parents, root):
        fields = details.get(pid)
        if fields is None:
            continue
        read = written = None
        try:
            counters = dict(line.split(": ", 1) for line in Path(f"/proc/{pid}/io").read_text().splitlines())
            # rchar/wchar are logical transfer counts, not physical media I/O.
            read, written = int(counters["rchar"]), int(counters["wchar"])
        except (OSError, ValueError, KeyError):
            pass
        records.append(ProcessRecord(pid, parents[pid], int(fields[19]), int(fields[21]) * page,
                                     (int(fields[11]) + int(fields[12])) / hz, read, written))
    return records


def _snapshot(root):
    if sys.platform == "win32":
        return _windows_tree(root)
    if sys.platform.startswith("linux"):
        return _linux_tree(root)
    return []


def _usable_cpus():
    count = getattr(os, "process_cpu_count", None)
    if count is not None:
        return count()
    if hasattr(os, "sched_getaffinity"):
        return len(os.sched_getaffinity(0))
    return os.cpu_count()


def machine_context(path):
    """Sanitized static hardware and selected volume class observation."""
    memory = filesystem = medium = power = None
    if sys.platform == "win32":
        import ctypes as c
        from ctypes import wintypes as w

        class Memory(c.Structure):
            _fields_ = [("length", w.DWORD), ("load", w.DWORD)] + [(name, c.c_ulonglong)
                       for name in ("total", "available", "page_total", "page_available", "virtual_total",
                                    "virtual_available", "extended_available")]

        class Power(c.Structure):
            _fields_ = [("ac", c.c_ubyte), ("battery", c.c_ubyte), ("percent", c.c_ubyte),
                        ("flags", c.c_ubyte), ("life", w.DWORD), ("full_life", w.DWORD)]

        k = c.windll.kernel32
        status = Memory()
        status.length = c.sizeof(status)
        if k.GlobalMemoryStatusEx(c.byref(status)):
            memory = int(status.total)
        state = Power()
        if k.GetSystemPowerStatus(c.byref(state)):
            power = {0: "battery", 1: "AC"}.get(state.ac)
        volume = str(Path(path).anchor)
        kind = k.GetDriveTypeW(c.c_wchar_p(volume))
        medium = {2: "removable", 3: "fixed", 4: "network", 5: "optical", 6: "RAM disk"}.get(kind)
        fs = c.create_unicode_buffer(256)
        if k.GetVolumeInformationW(c.c_wchar_p(volume), None, 0, None, None, None, fs, len(fs)):
            filesystem = fs.value
    elif sys.platform.startswith("linux"):
        try:
            memory = os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        except (OSError, ValueError):
            pass
    usable = _usable_cpus()
    return {"os": platform.system(), "release": platform.release(), "os_version": platform.version(),
            "architecture": platform.machine(), "cpu_description": platform.processor() or None,
            "logical_cpus": os.cpu_count(), "usable_logical_cpus": usable, "total_ram_bytes": memory,
            "python_version": platform.python_version(), "selected_volume_class": medium,
            "selected_filesystem": filesystem, "power_source": power}


class ProcessTreeMonitor:
    def __init__(self, selected_directory):
        self._directory = Path(selected_directory)
        self._root = os.getpid()
        self._stop = Event()
        self._samples = 0
        self._max_processes = 0
        self._peak_rss = None
        self._first = {}
        self._last = {}
        self._free = None
        self._errors = 0
        self._thread = None
        self._elapsed = None

    def _sample(self):
        try:
            records = _snapshot(self._root)
            if not records:
                self._errors += 1
            self._samples += 1
            self._max_processes = max(self._max_processes, len(records))
            available_rss = [r.rss for r in records if r.rss is not None]
            if available_rss:
                self._peak_rss = max(self._peak_rss or 0, sum(available_rss))
            for record in records:
                key = record.pid, record.birth
                if key not in self._first and len(self._first) >= 256:
                    self._errors += 1
                    continue
                self._first.setdefault(key, record)
                self._last[key] = record
        except (OSError, ValueError, AttributeError, IndexError):
            self._errors += 1
        try:
            free = shutil.disk_usage(self._directory).free
            self._free = free if self._free is None else min(self._free, free)
        except OSError:
            self._errors += 1

    def _loop(self):
        while not self._stop.wait(_INTERVAL):
            self._sample()

    def __enter__(self):
        self._start = monotonic()
        self._sample()
        self._thread = Thread(target=self._loop, name="gam-generated-telemetry", daemon=False)
        self._thread.start()
        return self

    def __exit__(self, *_):
        self._stop.set()
        self._thread.join()
        self._sample()
        self._elapsed = monotonic() - self._start

    def report(self):
        if self._elapsed is None:
            raise ValueError("Collect stopped telemetry before reporting.")
        def total(key):
            values = []
            for identity, last in self._last.items():
                end = getattr(last, key)
                start = getattr(self._first[identity], key)
                if end is not None and start is not None:
                    values.append(max(0, end - start))
            return sum(values) if values else None
        cpu = total("cpu")
        usable = _usable_cpus()
        return {"sampling_interval_seconds": _INTERVAL, "samples": self._samples,
                "observation_errors": self._errors, "elapsed_seconds": self._elapsed,
                "observed_process_count": len(self._last),
                "max_observed_simultaneous_processes": self._max_processes,
                "peak_sampled_working_set_sum_bytes": self._peak_rss,
                "sampled_cpu_seconds_lower_bound": cpu,
                "sampled_cpu_capacity_fraction_lower_bound": cpu / self._elapsed / usable if cpu is not None and usable and self._elapsed else None,
                "sampled_logical_read_bytes_lower_bound": total("read"),
                "sampled_logical_write_bytes_lower_bound": total("written"),
                "minimum_observed_free_bytes": self._free,
                "limitations": "Sampled lower bounds may miss short-lived children; working-set sum can double-count shared pages; logical I/O is not physical disk traffic."}
