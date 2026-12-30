"""Durable, independent acquisition stages; no implicit production access.

Each stage must be idempotent for a job ID: recovery retries an interrupted
handler with the same input and previous committed receipts. Handlers own
verification and filesystem reconciliation. Only successful receipts advance.
"""
from __future__ import annotations

import json
import errno
import os
import stat
import sqlite3
import threading
from time import monotonic
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

STAGES = ("download", "extract", "artwork")
SCHEDULING_MODES = ("auto", "parallel", "synchronized")
from ..core.state_format import QUEUE_APPLICATION_ID as _APP_ID
_FORMAT = 1


def _json(value):
    return json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":"))


@dataclass(frozen=True)
class PipelineJob:
    job_id: str
    version_id: str
    stage: str
    state: str
    request: dict
    receipts: dict
    attempts: int
    error: str | None
    bytes_done: int = 0
    bytes_total: int | None = None


class PipelineBusy(RuntimeError):
    pass


class PersistentPipeline:
    """One dispatcher per owned ledger, one worker per independent stage."""

    def __init__(self, path: Path, *, artwork_only=False):
        self.artwork_only = artwork_only
        self.path = Path(path).absolute()
        if not self.path.parent.is_dir():
            raise ValueError("Ledger parent must already be an owned directory")
        lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self._control = self.path.with_suffix(self.path.suffix + ".stage-control.json")
        for p in (self.path, lock_path, self._control, *self.path.parents):
            try:
                info = p.lstat()
            except FileNotFoundError:
                continue
            if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                    or (p in (self.path, lock_path, self._control)
                        and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1))):
                raise ValueError("Linked or non-regular ledger paths are not supported")
        self._lock = lock_path.open("a+b")
        self._closed = False
        self._workers = []
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._active = threading.RLock()
        self._progress = {}
        self._deferred_until = {}
        self._artwork_deferred_until = 0
        try:
            self._lock.seek(0, 2)
            if not self._lock.tell():
                self._lock.write(b"0")
                self._lock.flush()
            self._lock.seek(0)
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(self._lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                raise PipelineBusy("Another acquisition dispatcher owns this ledger") from exc
            self._control_bytes = self._read_stage_control()
            self._paused = set() if self._control_bytes is None else set(json.loads(self._control_bytes)["paused"])
            self._mode = "parallel" if self._control_bytes is None else json.loads(self._control_bytes).get("mode", "parallel")
            self._effective_mode = "synchronized" if self._mode in ("auto", "synchronized") else "parallel"
            fresh = not self.path.exists()
            if fresh:
                with self.path.open("xb"):
                    pass
            with self._transaction() as db:
                if fresh:
                    db.execute(f"PRAGMA application_id={_APP_ID}")
                    db.execute(f"PRAGMA user_version={_FORMAT}")
                elif (db.execute("PRAGMA application_id").fetchone()[0] != _APP_ID
                      or db.execute("PRAGMA user_version").fetchone()[0] != _FORMAT
                      or db.execute("PRAGMA quick_check").fetchone()[0] != "ok"):
                    raise ValueError("Not a supported acquisition ledger")
                tables = db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                if not fresh and [row[0] for row in tables] != ["pipeline_jobs"]:
                    raise ValueError("Unexpected acquisition ledger schema")
                db.execute("""CREATE TABLE IF NOT EXISTS pipeline_jobs (
                    job_id TEXT PRIMARY KEY, version_id TEXT NOT NULL UNIQUE,
                    stage TEXT NOT NULL CHECK(stage IN ('download','extract','artwork')),
                    state TEXT NOT NULL CHECK(state IN ('pending','running','failed','complete')),
                    request TEXT NOT NULL, receipts TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0, error TEXT, token TEXT
                )""")
                if artwork_only and db.execute("SELECT 1 FROM pipeline_jobs WHERE stage!='artwork' LIMIT 1").fetchone():
                    raise ValueError("Artwork ledger contains a non-artwork stage")
                # The exclusive process lock proves that no old worker remains.
                db.execute("UPDATE pipeline_jobs SET state='pending', token=NULL "
                           "WHERE state='running'")
        except BaseException:
            self._closed = True
            self._lock.close()
            raise

    @contextmanager
    def _transaction(self):
        if self._closed:
            raise RuntimeError("Pipeline is closed")
        db = sqlite3.connect(self.path, timeout=20, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _job(row, progress=None):
        return PipelineJob(row["job_id"], row["version_id"], row["stage"], row["state"],
                           json.loads(row["request"]), json.loads(row["receipts"]),
                           row["attempts"], row["error"],
                           *(progress or (0, None)))

    def enqueue(self, version_id: str, request: Mapping) -> PipelineJob:
        if self.artwork_only:
            raise ValueError("Use the artwork-only queue")
        if not isinstance(version_id, str) or not version_id.strip() or not request:
            raise ValueError("A stable library version and explicit source request are required")
        frozen = _json(dict(request))
        with self._transaction() as db:
            row = db.execute("SELECT * FROM pipeline_jobs WHERE version_id=?", (version_id,)).fetchone()
            if row is not None:
                if row["request"] != frozen:
                    raise ValueError("Version already has a job with different source or destination")
            else:
                key = uuid.uuid4().hex
                db.execute("INSERT INTO pipeline_jobs VALUES (?,?, 'download','pending',?,'{}',0,NULL,NULL)",
                           (key, version_id, frozen))
                row = db.execute("SELECT * FROM pipeline_jobs WHERE job_id=?", (key,)).fetchone()
        self._wake.set()
        return self._job(row)

    def enqueue_artwork(self, version_ids, *, retry_failed=False):
        """Batch stable version IDs; terminal failures require explicit retry."""
        if not self.artwork_only:
            raise ValueError("Artwork-only requests require a separate ledger")
        ids = tuple(dict.fromkeys(version_ids))
        if any(not isinstance(vid, str) or not vid.strip() for vid in ids):
            raise ValueError("Stable version IDs are required")
        changed = 0
        with self._transaction() as db:
            for vid in ids:
                row = db.execute("SELECT state FROM pipeline_jobs WHERE version_id=?", (vid,)).fetchone()
                if row is None:
                    db.execute("INSERT INTO pipeline_jobs VALUES (?,?,'artwork','pending',?,'{}',0,NULL,NULL)",
                               (uuid.uuid4().hex, vid, '{"standalone_artwork":true}'))
                    changed += 1
                elif retry_failed and row["state"] == "failed":
                    db.execute("UPDATE pipeline_jobs SET state='pending',error=NULL WHERE version_id=?", (vid,))
                    changed += 1
        if changed:
            self._wake.set()
        return changed

    def active_handler(self):
        with self._active:
            return bool(getattr(self, "_inflight", 0))

    def jobs(self) -> tuple[PipelineJob, ...]:
        with self._active:
            progress = dict(self._progress)
        with self._transaction() as db:
            result = []
            for row in db.execute("SELECT * FROM pipeline_jobs ORDER BY rowid"):
                value = progress.get(row["job_id"])
                matching = (value is not None and row["state"] == "running"
                            and value[:2] == (row["stage"], row["attempts"]))
                result.append(self._job(row, value[2:] if matching else None))
            return tuple(result)

    def report_progress(self, job, done, total=None):
        """Volatile verified-attempt byte counts; durable receipts remain authoritative."""
        if (type(done) is not int or done < 0 or
                (total is not None and (type(total) is not int or total < done))):
            raise ValueError("Invalid byte progress")
        with self._active:
            previous = self._progress.get(job.job_id)
            if previous is None or previous[:2] != (job.stage, job.attempts):
                raise RuntimeError("Progress belongs to a stale job attempt")
            if done < previous[2] or (previous[3] is not None and total != previous[3]):
                raise ValueError("Byte progress must be monotonic")
            self._progress[job.job_id] = (job.stage, job.attempts, done, total)

    def retry(self, job_id: str):
        with self._transaction() as db:
            if db.execute("UPDATE pipeline_jobs SET state='pending',error=NULL WHERE job_id=? "
                          "AND state='failed'", (job_id,)).rowcount != 1:
                raise ValueError("Only a failed job may be retried")
        self._wake.set()

    def reroute_extraction(self, reviewed, alternate, *, confirmed=False):
        self.reroute_extractions((reviewed,),alternate,confirmed=confirmed)

    def reroute_extractions(self, reviewed, alternate, *, confirmed=False):
        if confirmed is not True:
            raise PermissionError("Explicit alternate destination approval required")
        if (type(reviewed) is not tuple or not reviewed or type(alternate) is not dict
                or any(type(job) is not PipelineJob for job in reviewed)
                or len({job.job_id for job in reviewed})!=len(reviewed)):
            raise ValueError("Exact reviewed extractions and alternate target required")
        with self._active:
            if self.worker_state() != "stopped" or getattr(self, "_inflight", 0):
                raise RuntimeError("Stop acquisition before changing a job destination")
            with self._transaction() as db:
                for job in reviewed:
                    row = db.execute("SELECT * FROM pipeline_jobs WHERE job_id=?",(job.job_id,)).fetchone()
                    if (row is None or self._job(row) != job or job.stage != "extract"
                            or job.state not in ("pending","failed") or set(job.receipts) != {"download"}):
                        raise ValueError("Extraction job changed or is no longer eligible")
                    request = {**job.request,"alternate_output":alternate}
                    db.execute("UPDATE pipeline_jobs SET request=?,state='pending',error=NULL WHERE job_id=?",
                               (_json(request),job.job_id))
            for job in reviewed:
                self._deferred_until.pop(job.job_id,None)
            self._wake.set()

    def _claim(self, stage):
        if stage not in STAGES:
            raise ValueError("Unknown pipeline stage")
        if stage == "artwork" and self._artwork_deferred_until > monotonic():
            return None
        with self._transaction() as db:
            if stage == "download" and self._effective_mode == "synchronized":
                # A failed or space-deferred extraction retains its ZIP. Do
                # not accumulate further downloads until it is finalized.
                if db.execute("SELECT 1 FROM pipeline_jobs WHERE stage='extract' "
                              "AND state IN ('pending','running','failed') LIMIT 1").fetchone():
                    return None
                if db.execute("SELECT 1 FROM pipeline_jobs WHERE stage='download' "
                              "AND state='running' LIMIT 1").fetchone():
                    return None
            now = monotonic()
            rows = db.execute("SELECT * FROM pipeline_jobs WHERE stage=? AND state='pending' "
                              "ORDER BY rowid", (stage,))
            row = next((row for row in rows if self._deferred_until.get(row["job_id"], 0) <= now), None)
            if row is None:
                return None
            self._deferred_until.pop(row["job_id"], None)
            token = uuid.uuid4().hex
            db.execute("UPDATE pipeline_jobs SET state='running',token=?,attempts=attempts+1,error=NULL "
                       "WHERE job_id=?", (token, row["job_id"]))
            row = db.execute("SELECT * FROM pipeline_jobs WHERE job_id=?", (row["job_id"],)).fetchone()
            return self._job(row), token

    def _finish(self, job, token, receipt=None, error=None, *, deferred=False):
        with self._transaction() as db:
            if error is None:
                receipts = {**job.receipts, job.stage: receipt}
                index = STAGES.index(job.stage)
                last = index == len(STAGES) - 1
                stage = job.stage if last else STAGES[index + 1]
                values = ("complete" if last else "pending", stage, _json(receipts), None)
            else:
                values = ("pending" if deferred else "failed", job.stage, _json(job.receipts), error)
            if db.execute("UPDATE pipeline_jobs SET state=?,stage=?,receipts=?,error=?,token=NULL "
                          "WHERE job_id=? AND token=? AND state='running'",
                          (*values, job.job_id, token)).rowcount != 1:
                raise RuntimeError("Pipeline lease was lost")
        self._wake.set()

    def _read_stage_control(self):
        if not self._control.exists() and not self._control.is_symlink():
            return None
        info = self._control.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 4096
                or getattr(info, "st_file_attributes", 0) & 0x400):
            raise ValueError("Unexpected acquisition stage control file")
        raw = self._control.read_bytes()
        value = json.loads(raw.decode("ascii"))
        if (type(value) is not dict or set(value) not in ({"format", "paused"}, {"format", "paused", "mode"}) or value["format"] != 1
                or value.get("mode", "parallel") not in SCHEDULING_MODES
                or type(value["paused"]) is not list or not all(stage in STAGES for stage in value["paused"])
                or len(set(value["paused"])) != len(value["paused"])):
            raise ValueError("Invalid acquisition stage control")
        return raw

    def paused_stages(self):
        with self._active:
            return tuple(stage for stage in STAGES if stage in self._paused)

    def set_stage_paused(self, stage, paused):
        """Finish the active stage handler, then stop claiming only that stage."""
        if stage not in STAGES or type(paused) is not bool:
            raise ValueError("Exact stage and pause state required")
        with self._active:
            if self._closed:
                raise RuntimeError("Pipeline is closed")
            if self._read_stage_control() != self._control_bytes:
                raise ValueError("Acquisition stage control changed outside dispatcher")
            updated = set(self._paused)
            if paused:
                updated.add(stage)
            else:
                updated.discard(stage)
            if updated == self._paused:
                return
            self._publish_control(updated, self._mode)

    @property
    def scheduling_mode(self):
        with self._active:
            return self._mode

    @property
    def effective_scheduling_mode(self):
        with self._active:
            return self._effective_mode

    def configure_scheduling(self, mode, *, shared_volume, confirmed=False):
        if mode not in SCHEDULING_MODES or type(shared_volume) is not bool:
            raise ValueError("Invalid scheduling mode or volume evidence")
        if mode == "parallel" and shared_volume and confirmed is not True:
            raise PermissionError("Acknowledge shared-volume performance and capacity warning")
        with self._active:
            if self._closed or self.worker_state() != "stopped" or getattr(self, "_inflight", 0):
                raise RuntimeError("Stop acquisition before changing scheduling")
            if self._read_stage_control() != self._control_bytes:
                raise ValueError("Acquisition stage control changed outside dispatcher")
            self._publish_control(self._paused, mode)
            self.resolve_scheduling(shared_volume)

    def resolve_scheduling(self, shared_volume):
        if type(shared_volume) is not bool:
            raise ValueError("Exact current volume relationship required")
        with self._active:
            if self._closed or self.worker_state() != "stopped" or getattr(self, "_inflight", 0):
                raise RuntimeError("Stop acquisition before resolving scheduling")
            self._effective_mode = ("synchronized" if shared_volume else "parallel") if self._mode == "auto" else self._mode
            return self._effective_mode

    def _publish_control(self, paused, mode):
        raw = (_json({"format":1,"paused":[name for name in STAGES if name in paused],
                      "mode":mode})+"\n").encode("ascii")
        stage_file = self._control.with_name(self._control.name + "." + uuid.uuid4().hex + ".pending")
        with stage_file.open("xb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        if self._read_stage_control() != self._control_bytes:
            raise ValueError("Acquisition stage control changed during publication")
        if self._control_bytes is None:
            if os.name == "nt":
                stage_file.rename(self._control)
            else:
                os.link(stage_file,self._control)
                stage_file.unlink()
        else:
            os.replace(stage_file,self._control)
        self._control_bytes = raw
        self._paused = set(paused)
        self._mode = mode
        self._wake.set()

    def run_next(self, stage: str, handler: Callable[[PipelineJob], Mapping]) -> bool:
        # The independent public method is also useful for deterministic tests.
        with self._active:
            if stage not in STAGES:
                raise ValueError("Unknown pipeline stage")
            if self._stop.is_set() or stage in self._paused:
                return False
            claimed = self._claim(stage)
            if claimed is None:
                return False
            job, token = claimed
            self._progress[job.job_id] = (job.stage, job.attempts, 0, None)
            self._inflight = getattr(self, "_inflight", 0) + 1
        try:
            try:
                receipt = handler(job)
                if not isinstance(receipt, Mapping) or not receipt:
                    raise ValueError("Stage did not supply committed verification evidence")
                receipt = json.loads(_json(dict(receipt)))
            except Exception as exc:
                from .runtime_capacity import CapacityWait
                from .artwork_transport import ArtworkDeferred
                if job.stage == "artwork" and isinstance(exc, ArtworkDeferred):
                    with self._active:
                        self._artwork_deferred_until = monotonic() + exc.seconds
                    self._finish(job, token, error=str(exc), deferred=True)
                    return True
                wait = exc if isinstance(exc, CapacityWait) and exc.role == job.stage else None
                if (wait is None and job.stage in ("download", "extract") and isinstance(exc, OSError)
                        and (exc.errno == errno.ENOSPC or getattr(exc, "winerror", None) in (39, 112))):
                    wait = CapacityWait(job.stage, "storage ran out during the owned write; retained for retry")
                if wait is not None:
                    # Keep the exact job/receipts eligible, but give fitting
                    # later jobs a chance before retrying this volume.
                    with self._active:
                        self._deferred_until[job.job_id] = monotonic() + 15
                    self._finish(job, token, error=str(wait)[:1000], deferred=True)
                else:
                    self._finish(job, token, error=f"{type(exc).__name__}: {exc}"[:1000])
            else:
                self._finish(job, token, receipt=receipt)
        finally:
            with self._active:
                self._progress.pop(job.job_id, None)
                self._inflight -= 1
        return True

    def start(self, handlers: Mapping[str, Callable[[PipelineJob], Mapping]]):
        stages = ("artwork",) if self.artwork_only else STAGES
        if set(handlers) != set(stages) or not all(callable(h) for h in handlers.values()):
            raise ValueError("Exact stage handlers are required")
        with self._active:
            self.worker_state()
            if self._closed or self._workers:
                raise RuntimeError("Pipeline workers already started or dispatcher closed")
            self._stop.clear()
            def work(stage, handler):
                while not self._stop.is_set():
                    if not self.run_next(stage, handler):
                        self._wake.wait(0.2)
                        self._wake.clear()
            self._workers = [threading.Thread(target=work, args=(stage, handlers[stage]),
                                               name=f"GAM-{stage}", daemon=False)
                             for stage in stages]
            for worker in self._workers:
                worker.start()

    def request_stop(self):
        """Thread-safe nonblocking stop request; active handlers may settle."""
        with self._active:
            self._stop.set()
            self._wake.set()

    def worker_state(self):
        """Reap finished threads without blocking a GUI event loop."""
        with self._active:
            if self._workers and not any(worker.is_alive() for worker in self._workers):
                for worker in self._workers:
                    worker.join()
                self._workers.clear()
            if not self._workers:
                return "stopped"
            return "stopping" if self._stop.is_set() else "running"

    def stop_after_current(self):
        self.request_stop()
        for worker in tuple(self._workers):
            worker.join()
        self.worker_state()

    def close(self):
        self.stop_after_current()
        with self._active:
            if getattr(self, "_inflight", 0):
                raise PipelineBusy("Wait for an externally dispatched handler to finish")
            if not self._closed:
                self._closed = True
                self._lock.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
