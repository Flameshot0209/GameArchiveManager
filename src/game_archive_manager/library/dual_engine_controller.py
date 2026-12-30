"""Development-only nonblocking application boundary for reviewed queue sessions.

The creating thread submits at most one explicit operation, then collects its
result by polling. Durable operations run on one dedicated control thread,
not the caller/UI thread. The underlying queue still owns review identity,
admission, worker joining, settlement and failure checks. No implicit command
queue, callback execution, next-batch admission, release, retry or recovery.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import get_ident

from .dual_engine_queue_session import ReviewedQueueSession, QueueReview
from .dual_engine_settlement import SettlementPreview


@dataclass(frozen=True)
class ControllerStatus:
    phase: str
    batch_count: int
    operation: str | None
    pause_requested: bool
    closed: bool


@dataclass(frozen=True)
class ControllerCompletion:
    operation: str
    result: object
    phase: str
    batch_count: int
    error: str | None


class ReviewedQueueController:
    """Single-owner-thread command bridge; caller polls instead of blocking."""

    def __init__(self, session, *, development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit development-only controller required.")
        if type(session) is not ReviewedQueueSession or session.phase != "ready":
            raise ValueError("Exact ready reviewed queue session required.")
        self._session = session
        self._owner = get_ident()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gam-queue-control")
        self._future = None
        self._operation = None
        self._phase = session.phase
        self._batch_count = session.batch_count
        self._closed = False
        self._review = None
        self._settlement = None

    def _check_owner(self):
        if get_ident() != self._owner:
            raise RuntimeError("Controller operations require the creating thread.")

    def _check_idle(self):
        self._check_owner()
        if self._closed:
            raise RuntimeError("Queue controller is closed.")
        if self._future is not None:
            raise RuntimeError("Collect the outstanding operation before submitting another.")

    @property
    def status(self):
        self._check_owner()
        return ControllerStatus(self._phase, self._batch_count, self._operation,
                                self._session.pause_requested, self._closed)

    def _submit(self, operation, function, *args, **kwargs):
        self._check_idle()

        def execute():
            try:
                result = function(*args, **kwargs)
                error = None
            except BaseException as exc:
                # Retain actual session phase and error. Never fabricate a
                # successful stop or swallow a failure as completed work.
                result = None
                error = type(exc).__name__ + ": " + str(exc)
            return ControllerCompletion(operation, result, self._session.phase,
                                        self._session.batch_count, error)

        self._future = self._executor.submit(execute)
        self._operation = operation

    def review_next(self):
        self._check_idle()
        self._review = None
        self._submit("review_next", self._session.review_next)

    def run_next(self, review, *, confirmed=False):
        self._check_idle()
        if confirmed is not True:
            raise PermissionError("Explicit next-batch confirmation required.")
        if type(review) is not QueueReview or review is not self._review:
            raise ValueError("Exact collected ready review required.")
        self._review = None
        self._submit("run_next", self._session.run_next, review, confirmed=True)

    def review_settlement(self):
        self._check_idle()
        self._settlement = None
        self._submit("review_settlement", self._session.review_settlement)

    def confirm_settlement(self, preview, *, reason, writes_stopped=False, confirmed=False):
        self._check_idle()
        if confirmed is not True or writes_stopped is not True:
            raise PermissionError("Independent stopped-write attestation and confirmation required.")
        if type(preview) is not SettlementPreview or preview is not self._settlement:
            raise ValueError("Exact collected settlement preview required.")
        self._settlement = None
        self._submit("confirm_settlement", self._session.confirm_settlement,
                     preview, reason=reason, writes_stopped=True, confirmed=True)

    def request_pause(self):
        self._check_owner()
        if self._closed or self._operation == "close":
            raise RuntimeError("Queue controller is closing or closed.")
        self._review = None
        self._session.request_pause()

    def resume(self, *, confirmed=False):
        self._check_idle()
        if confirmed is not True:
            raise PermissionError("Explicit queue resume confirmation required.")
        self._review = None
        self._submit("resume", self._session.resume, confirmed=True)

    def close(self):
        """Submit safe-boundary closure; collect completion before disposal.

        A busy controller refuses closure. Request pause and collect the
        actual outstanding result first; never cancel or join on the UI thread.
        Closing does not settle reservations.
        """
        self._check_idle()
        self._review = self._settlement = None
        self._submit("close", self._session.close)

    def poll(self):
        """Return one completed command, or None without waiting for I/O."""
        self._check_owner()
        future = self._future
        if future is None or not future.done():
            return None
        completed = future.result()
        self._future = self._operation = None
        self._phase, self._batch_count = completed.phase, completed.batch_count
        if completed.error is None:
            if (completed.operation == "review_next"
                    and type(completed.result) is QueueReview
                    and completed.result.status == "ready"
                    and not self._session.pause_requested):
                self._review = completed.result
            elif completed.operation == "review_settlement":
                self._settlement = completed.result
            elif completed.operation == "close":
                self._closed = True
                self._executor.shutdown(wait=False)
        if completed.phase == "review_required":
            self._review = self._settlement = None
        return completed
