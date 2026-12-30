"""Development-only owner-thread bridge for successive reviewed linked pairs.

One command at a time; no implicit next action or settlement. The controller
owns its session exclusively until closure. Polling and pause never join workers.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import get_ident

from .dual_linked_queue_session import LinkedSessionReview, ReviewedLinkedQueueSession

_DISPATCH = ("download_ready", "publication_required", "extraction_ready")
_SETTLEMENT = ("download_settlement_required", "extraction_settlement_required")


@dataclass(frozen=True)
class LinkedControllerStatus:
    stage: str
    completed_pairs: int
    operation: str | None
    pause_requested: bool
    closed: bool


@dataclass(frozen=True)
class LinkedControllerCompletion:
    operation: str
    result: object
    stage: str
    completed_pairs: int
    error: str | None
    last_session_result: object


class ReviewedLinkedQueueController:
    """Exclusive owner of a fresh reviewed linked session; submit then poll."""

    def __init__(self, session, *, development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit development-only linked controller required.")
        if (type(session) is not ReviewedLinkedQueueSession
                or session.stage != "download_ready" or session.completed_pairs != 0
                or session._pause.is_set() or session._issued is not None):
            raise ValueError("Fresh unpaused unreviewed linked session required.")
        self._session = session
        self._owner = get_ident()
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gam-linked-control")
        self._future = self._operation = self._review = None
        self._stage = session.stage
        self._completed_pairs = session.completed_pairs
        self._paused = self._closed = False

    def _check_owner(self):
        if get_ident() != self._owner:
            raise RuntimeError("Controller operations require the creating thread.")

    def _check_idle(self):
        self._check_owner()
        if self._closed:
            raise RuntimeError("Linked controller is closed.")
        if self._future is not None:
            raise RuntimeError("Collect the outstanding operation before submitting another.")

    @property
    def status(self):
        self._check_owner()
        return LinkedControllerStatus(self._stage, self._completed_pairs, self._operation,
                                      self._paused, self._closed)

    def _submit(self, operation, function, *args, **kwargs):
        self._check_idle()

        def execute():
            try:
                result = function(*args, **kwargs)
                error = None
            except BaseException as exc:
                result = None
                error = type(exc).__name__ + ": " + str(exc)
            return LinkedControllerCompletion(operation, result, self._session.stage,
                self._session.completed_pairs, error, self._session.last_result)

        self._future = self._executor.submit(execute)
        self._operation = operation

    def review_next(self):
        self._check_idle()
        self._review = None
        self._submit("review_next", self._session.review_next)

    def _check_review(self, review, stages):
        if (type(review) is not LinkedSessionReview or review is not self._review
                or review.stage not in stages):
            raise ValueError("Exact collected linked review for this operation required.")

    def confirm_next(self, review, *, confirmed=False):
        self._check_idle()
        if confirmed is not True:
            raise PermissionError("Explicit linked dispatch confirmation required.")
        self._check_review(review, _DISPATCH)
        if self._paused:
            raise RuntimeError("Linked dispatch paused; resume and review again.")
        self._review = None
        self._submit("confirm_next", self._session.confirm_next, review, confirmed=True)

    def confirm_settlement(self, review, *, reason, writes_stopped=False, confirmed=False):
        self._check_idle()
        if writes_stopped is not True or confirmed is not True:
            raise PermissionError("Independent stopped-write attestation and confirmation required.")
        self._check_review(review, _SETTLEMENT)
        self._review = None
        self._submit("confirm_settlement", self._session.confirm_settlement, review,
                     reason=reason, writes_stopped=True, confirmed=True)

    def request_pause(self):
        self._check_owner()
        if self._closed or self._operation in ("close", "resume"):
            raise RuntimeError("Cannot pause during closure or resume.")
        self._session.request_pause()
        self._paused = True
        if self._review is not None and self._review.stage in _DISPATCH:
            self._review = None

    def resume(self, *, confirmed=False):
        self._check_idle()
        if confirmed is not True:
            raise PermissionError("Explicit linked resume confirmation required.")
        if not self._paused:
            raise RuntimeError("Linked controller is not paused.")
        self._review = None
        self._submit("resume", self._session.resume, confirmed=True)

    def close(self):
        self._check_idle()
        self._review = None
        self._submit("close", self._session.close)

    def poll(self):
        self._check_owner()
        future = self._future
        if future is None or not future.done():
            return None
        completed = future.result()
        self._future = self._operation = None
        self._stage, self._completed_pairs = completed.stage, completed.completed_pairs
        if completed.error is None:
            if completed.operation == "review_next" and type(completed.result) is LinkedSessionReview:
                review = completed.result
                if review.stage in _SETTLEMENT or (review.stage in _DISPATCH and not self._paused):
                    self._review = review
            elif completed.operation == "resume":
                self._paused = False
            elif completed.operation == "close":
                self._closed = True
                self._executor.shutdown(wait=False)
        if completed.error is not None or completed.stage == "review_required":
            self._review = None
        return completed
