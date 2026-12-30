"""Nonblocking owner-thread bridge for an exact generated native extraction.

No Qt objects, real paths, downloads, automatic settlement or retry enter
the background worker. Cancel is a cooperative request at the extraction
engine's safe boundaries, never proof that writes have stopped.
"""
from contextlib import ExitStack
from dataclasses import dataclass
from threading import Event, Lock, Thread, get_ident

from ..core.runtime_workload_gate import RuntimeWorkloadGate, optional_workload_admission
from .native_extraction_coordinator import NativeExtractionCoordinator
from .synthetic_extraction import ExtractionProgress, ExtractionResult


@dataclass(frozen=True)
class NativeExtractionActivity:
    job_id: str
    progress: ExtractionProgress | None
    cancel_requested: bool


@dataclass(frozen=True)
class NativeExtractionCompletion:
    job_id: str
    result: ExtractionResult | None
    error: str | None
    cancel_requested: bool


class _Mailbox:
    def __init__(self):
        self.lock = Lock()
        self.cancel = Event()
        self.progress = None
        self.result = None
        self.error = None


class NativeExtractionController:
    """Permit exactly one reviewed dispatch until its worker is collected."""
    def __init__(self, coordinator, *, development_mode=False, resource_gate=None):
        if development_mode is not True or type(coordinator) is not NativeExtractionCoordinator:
            raise PermissionError("Explicit generated-only extraction controller required.")
        coordinator._check()
        runtime = None if coordinator._runtime_run is None else coordinator._runtime_run.runtime
        if resource_gate is not None:
            if runtime is None or type(resource_gate) is not RuntimeWorkloadGate:
                raise ValueError("Exact generated workload gate required.")
            resource_gate.require_runtime(runtime)
        self._runtime, self._resource_gate = runtime, resource_gate
        self._lease_stack = None
        self._coordinator = coordinator
        self._owner = get_ident()
        self._thread = self._mailbox = self._job_id = self._handoff = None

    def _check_owner(self):
        if get_ident() != self._owner:
            raise RuntimeError("Generated extraction controller requires its creating thread.")

    @property
    def active(self):
        self._check_owner()
        return self._thread is not None

    @property
    def activity(self):
        self._check_owner()
        if not self.active:
            return None
        box = self._mailbox
        with box.lock:
            return NativeExtractionActivity(self._job_id, box.progress, box.cancel.is_set())

    def start(self, handoff, preview, *, confirmed=False):
        self._check_owner()
        if self.active:
            raise RuntimeError("Collect the active generated extraction before another dispatch.")
        box = _Mailbox()
        # Acquire on the controller's owner thread before consuming the
        # reviewed dispatch. Retain through worker termination and collection.
        lease = ExitStack()
        try:
            lease.enter_context(optional_workload_admission(self._runtime, self._resource_gate, "extraction",
                development_mode=True, confirmed=confirmed))
            dispatch = self._coordinator._claim_extraction(handoff, preview, confirmed=confirmed)
        except BaseException:
            lease.close()
            raise
        self._lease_stack = lease
        job_id = dispatch.handoff.demand.job_id
        coordinator = self._coordinator

        def progress(value):
            if (type(value) is not ExtractionProgress or value.ownership.job_id != job_id
                    or value.ownership.reservation_id != preview.job.reservation_id
                    or value.members_total != len(preview.archive.members)
                    or value.bytes_total != preview.archive.expanded_bytes
                    or not 0 <= value.members_completed <= value.members_total
                    or not 0 <= value.bytes_completed <= value.bytes_total):
                raise ValueError("Exact generated extraction progress ownership required.")
            with box.lock:
                if (box.progress is not None and
                        (value.ownership != box.progress.ownership
                         or value.members_completed < box.progress.members_completed
                         or value.bytes_completed < box.progress.bytes_completed)):
                    raise ValueError("Generated extraction progress regressed or changed attempt.")
                box.progress = value

        def execute():
            try:
                result = coordinator._run_claimed(dispatch, on_progress=progress,
                                                  should_cancel=lambda _: box.cancel.is_set())
            except BaseException as exc:
                with box.lock:
                    box.error = type(exc).__name__ + ": " + str(exc)
            else:
                with box.lock:
                    box.result = result

        try:
            thread = Thread(target=execute, name="gam-native-generated-extraction", daemon=False)
            self._thread, self._mailbox, self._job_id, self._handoff = thread, box, job_id, handoff
            thread.start()
        except BaseException:
            # An unstarted token is disarmed before clearing the owner state.
            # If a worker claimed it, keep the thread and require collection.
            if coordinator._reject_unstarted(dispatch):
                self._thread = self._mailbox = self._job_id = self._handoff = None
                self._lease_stack.close()
                self._lease_stack = None
            raise

    def request_cancel(self, job_id, *, confirmed=False):
        self._check_owner()
        if confirmed is not True:
            raise PermissionError("Explicit active generated extraction cancellation required.")
        if not self.active or job_id != self._job_id:
            raise ValueError("Exact active generated extraction required.")
        self._mailbox.cancel.set()

    def poll(self):
        self._check_owner()
        thread = self._thread
        if thread is None or thread.is_alive():
            return None
        # No blocking join: the thread has already terminated. The mailbox
        # and worker guard are still retained until the owner collects them.
        box = self._mailbox
        with box.lock:
            result, error = box.result, box.error
            if error is None and (type(result) is not ExtractionResult
                                  or result.ownership.job_id != self._job_id
                                  or self._coordinator._results.get(self._job_id) is not result
                                  or self._coordinator.busy):
                error = "No exact returned extraction result; reconcile generated evidence."
                result = None
                self._coordinator._mark_uncertain(self._handoff)
            completion = NativeExtractionCompletion(self._job_id, result, error, box.cancel.is_set())
        self._thread = self._mailbox = self._job_id = self._handoff = None
        self._lease_stack.close()
        self._lease_stack = None
        return completion
