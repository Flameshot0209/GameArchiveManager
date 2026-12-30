"""Owner-authorized generated batch orchestration using the exact existing gates.

The timer owns workflow state, not the current visual tab. This deliberately
does not adopt external sources, destination folders, or production database
writes. The existing evidence retention contract is not weakened.
"""
import json
import os
import sqlite3
from pathlib import Path
from time import monotonic
from tempfile import mkdtemp

from PySide6.QtCore import QObject, QTimer, Signal

from ..core.runtime_owned_directory import RuntimeOwnedDirectory

_DEV = {"development_mode": True}
_CONFIRM = {"confirmed": True}
_ERRORS = (ValueError, RuntimeError, OSError, sqlite3.Error)


class BatchEvidence:
    """Exclusive, flushed receipt files, independent of the locator sources."""
    def __init__(self, driver):
        run = driver._runtime_run
        self._owned = None
        if run is not None:
            self._owned = RuntimeOwnedDirectory.create(run, "gam-owner-batch-evidence-", **_DEV, **_CONFIRM)
            self.path = self._owned.checked_directory()
        else:
            self.path = Path(mkdtemp(prefix="gam-owner-batch-evidence-"))
        self._identity = self.path.stat().st_dev, self.path.stat().st_ino
        if run is not None:
            self.write("runtime-receipt.json", run.receipt().encode("utf-8"))
            gate = run.require_workload_gate(driver._resource_gate)
            if gate is not None:
                self.write("workload-receipt.json", gate.receipt().encode("utf-8"))

    def _check(self):
        path = self._owned.checked_directory() if self._owned else self.path
        stat = path.stat()
        if path != self.path or (stat.st_dev, stat.st_ino) != self._identity:
            raise ValueError("Original batch evidence directory changed.")

    def write(self, name, raw):
        self._check()
        if not isinstance(raw, bytes) or not raw or len(raw) > 65536:
            raise ValueError("Bounded nonempty batch evidence required.")
        if Path(name).name != name or "/" in name or "\\" in name:
            raise ValueError("Exact batch evidence filename required.")
        if self._owned:
            path, identity = self._owned.create_file(name)
            with path.open("r+b") as stream:
                if (os.fstat(stream.fileno()).st_dev, os.fstat(stream.fileno()).st_ino) != identity:
                    raise ValueError("Batch receipt replaced.")
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            self._owned.checked_file(name, identity)
        else:
            path = self.path / name
            with path.open("xb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
        self._check()
        if path.read_bytes() != raw:
            raise ValueError("Batch receipt readback changed.")
        return path

    def record(self, name, data):
        return self.write(name, json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def eligible_batch_rows(driver):
    """Only fresh exact pending reviews; do not adopt existing transfers."""
    rows = []
    for item in driver.controller.capture().rows:
        flag = item.row.flag
        if (item.reconciliation_required or flag.transfer is not None or item.callback is not None
                or not (item.row.can_open or item.can_prepare or
                        (flag.status == "review_open" and flag.session_open and not item.page_registered))):
            continue
        candidates = tuple(d.candidate for d in item.row.search.selection.decisions if d.status == "eligible")
        if candidates:
            rows.append((item, candidates))
    return tuple(rows)


class GeneratedBatchRunner(QObject):
    changed = Signal()
    finished = Signal()

    def __init__(self, driver, parent=None):
        super().__init__(parent)
        self.driver = driver
        self.timer = QTimer(self)
        self.timer.setInterval(80)
        self.timer.timeout.connect(self.tick)
        self.active = False
        self.stop_requested = False
        self.stage = "idle"
        self.status = "No generated acquisition running."
        self.completed = 0
        self.total = 0
        self.evidence = None
        self.registration = None
        self.registration_receipt = None
        self._jobs = []
        self._job = None
        self.stopped_with_remaining = False
        self._deadline = 0
        self._handoff = None
        self._release = False
        self._native_saved = False

    def start(self, selections, *, confirmed=False):
        if confirmed is not True:
            raise PermissionError("Explicit generated batch authorization required.")
        if self.active or not self.driver.can_close or self.driver.extraction_active:
            raise ValueError("Finish active or manual operations before starting a generated batch.")
        available = {i.row.flag.flag_id: (i, cs) for i, cs in eligible_batch_rows(self.driver)}
        if type(selections) is not dict or not selections:
            raise ValueError("Select at least one generated game and exact candidate.")
        jobs = []
        for flag_id, candidate_id in selections.items():
            if flag_id not in available:
                raise ValueError("Pending review changed before batch start.")
            item, candidates = available[flag_id]
            if candidate_id not in {c.candidate_id for c in candidates}:
                raise ValueError("Exact eligible source candidate required.")
            jobs.append((flag_id, candidate_id, item.row.search.target.title))
        evidence = BatchEvidence(self.driver)
        from .generated_batch_recovery import batch_owner
        try:
            owner = batch_owner()
        except OSError:
            owner = None  # No automatic recovery without independent process identity.
        evidence.record("batch-plan.json", {"version": 2, "jobs": jobs, "generated_only": True,
            "owner": owner, "directory_identity": list(evidence._identity),
            "library_path": str(self.driver.generated.demo.library_path),
            "library_sha256": self.driver.generated.demo.library_sha256,
            "initial_registration_receipt": str(self.registration_receipt) if self.registration_receipt else None})
        self.evidence = evidence
        self._jobs = jobs
        self._job = None
        self.completed = 0
        self.total = len(jobs)
        self.active = True
        self.stop_requested = False
        self.stopped_with_remaining = False
        self._next()
        self.timer.start()

    def resume_remaining(self):
        if self.active or not self.stopped_with_remaining or not self._jobs:
            raise ValueError("No explicitly stopped remainder to resume.")
        selections = {flag: candidate for flag, candidate, _ in self._jobs}
        self.start(selections, confirmed=True)

    def stop_after_current(self):
        if self.active:
            self.stop_requested = True
            self.status = "Stopping after the current acquisition finishes safely."
            self.changed.emit()

    def _finish(self, message):
        self.active = False
        self.timer.stop()
        self.stage = "idle"
        self.status = message
        self.changed.emit()
        self.finished.emit()

    def _next(self):
        if self.stop_requested or not self._jobs:
            self.stopped_with_remaining = self.stop_requested and bool(self._jobs)
            self.evidence.record("batch-end.json", {"completed": self.completed,
                "total": self.total, "stopped_after_current": self.stopped_with_remaining})
            self._finish(f"{self.completed}/{self.total} generated acquisitions settled."
                         + (" Remaining jobs were not started." if self._jobs else ""))
            return
        self._job = self._jobs.pop(0)
        self._handoff = None
        self._release = False
        self._native_saved = False
        self.stage = "open"
        self._deadline = monotonic() + 180
        self.status = f"{self._job[2]} — preparing acquisition ({self.completed + 1}/{self.total})"
        self.changed.emit()

    def _current(self):
        matches = [i for i in self.driver.controller.capture().rows if i.row.flag.flag_id == self._job[0]]
        if len(matches) != 1 or matches[0].reconciliation_required:
            raise ValueError("Exact current review not available; retained evidence needs inspection.")
        return matches[0]

    def _record_locator(self, name, ticket):
        if ticket is None:
            raise ValueError("Exact restart locator unavailable.")
        return self.evidence.record(name, {"ticket": str(ticket.path), "sha256": ticket.sha256})

    def tick(self):
        if not self.active:
            return
        try:
            self._advance()
        except _ERRORS as exc:
            # Never silently abandon a live extraction. Its existing controller
            # still owns the worker and must be polled until stopped.
            if self.driver.extraction_active:
                self.status = f"Needs attention: {exc}; waiting for the active worker."
                self.stage = "extract"
                self.stop_requested = True
            else:
                self._finish(f"Needs attention: {exc}. Generated evidence retained at {self.evidence.path}.")
        self.changed.emit()

    def _advance(self):
        driver = self.driver
        title = self._job[2]
        serial = self.completed + 1
        if self.stage == "extract":
            controller = driver._extraction_controller
            activity = controller.activity
            if activity is not None and activity.progress is not None:
                p = activity.progress
                self.status = f"{title} — extracting {p.bytes_completed}/{p.bytes_total} bytes"
            completion = controller.poll()
            if completion is None:
                return
            if completion.error is not None or completion.result is None or completion.result.outcome != "completed":
                raise ValueError(f"Extraction did not complete: {completion.error or getattr(completion.result, 'outcome', 'unknown')}")
            self.stage = "settle"
            return
        if monotonic() > self._deadline:
            raise ValueError("Generated acquisition timed out; inspect the exact native evidence.")
        item = self._current()
        flag = item.row.flag
        session = driver.session_for(item)
        if self.stage == "open":
            if not item.can_prepare:
                driver.open_review(item)
            self.stage = "prepare"
        elif self.stage == "prepare":
            driver.prepare(item, self._job[1])
            self.stage = "start"
        elif self.stage == "start":
            driver.start(item)
            self.stage = "download"
        elif self.stage == "download":
            if session is None:
                raise ValueError("Native download session not found.")
            native = session.status
            if native.phase == "active":
                if not self._native_saved:
                    self._record_locator(f"download-{serial}.json", session._download_ticket)
                    self._native_saved = True
                if not self._release:
                    driver.release(item)
                    self._release = True
                self.status = f"{title} — downloading {native.received_bytes:,} bytes"
            elif native.phase == "awaiting_request":
                self.status = f"{title} — opening generated transfer"
            elif native.phase == "completed":
                if not self._native_saved:
                    self._record_locator(f"download-{serial}.json", session._download_ticket)
                    self._native_saved = True
                self.stage = "close"
            else:
                raise ValueError(f"Native transfer {native.phase}: {native.message}")
        elif self.stage == "close":
            if flag.session_open:
                driver.close_review(item)
            self.stage = "verify"
        elif self.stage == "verify":
            self.status = f"{title} — verifying download"
            driver.verify(item)
            self.stage = "prepare_queue"
        elif self.stage == "prepare_queue":
            driver.prepare_queue(item)
            self.stage = "enqueue"
        elif self.stage == "enqueue":
            driver.enqueue(item)
            self.stage = "admit"
        elif self.stage == "admit":
            self._handoff = driver.extraction_handoff(item)
            coordinator = driver._extraction
            review = coordinator.preview_admission(self._handoff)
            ticket = coordinator.prepare_admission_recovery(review, **_CONFIRM)
            self._record_locator(f"extraction-{serial}.json", ticket)
            result = coordinator.confirm_admission(review, capacity_authorized=True,
                recovery_ticket=ticket, locator_saved=True, **_CONFIRM)
            if not result.decision.admitted:
                raise ValueError(f"Storage deferred: {result.decision.status}")
            self.stage = "dispatch"
        elif self.stage == "dispatch":
            plan = driver._extraction.preview_extraction(self._handoff)
            driver.start_extraction(item, plan, **_CONFIRM)
            self.stage = "extract"
            self.status = f"{title} — extracting"
        elif self.stage == "settle":
            coordinator = driver._extraction
            review = coordinator.preview_settlement(self._handoff)
            if review.job.outcome != "completed":
                raise ValueError("Recorded extraction is not completed.")
            coordinator.confirm_settlement(review, writes_stopped=True, **_CONFIRM)
            # The generated original is immutable and the validated native
            # source is required by historical recovery. Retain it, not delete.
            completion = {"flag_id": flag.flag_id,
                "job_id": self._handoff.demand.job_id, "outcome": "completed",
                "source_retained": True}
            if driver._runtime_run is not None:
                from .generated_archive_registration import register_generated_archive
                self.status = f"{title} — registering the verified extracted file"
                placement, receipt, record = register_generated_archive(
                    driver, self._handoff, self.registration, confirmed=True)
                completion.update({"library_receipt": str(receipt),
                    "library_sha256": placement._digest, "version_id": record["version_id"],
                    "output": record["file_path"], "sha256": record["sha256"],
                    "bytes": record["size_bytes"]})
                self.evidence.record(f"completed-{serial}.json", completion)
                self.registration, self.registration_receipt = placement, receipt
            else:
                # Historical unscoped demos retain only their original evidence.
                self.evidence.record(f"completed-{serial}.json", completion)
            self.completed += 1
            self._next()
        else:
            raise ValueError("Unknown generated acquisition phase.")
