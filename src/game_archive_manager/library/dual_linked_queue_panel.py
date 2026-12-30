"""Isolated development-only Qt controls for reviewed linked synthetic pairs.

All durable operations are submitted through the owner-thread controller.
Only immutable reviewed plan evidence is displayed; no live filesystem reads,
production wiring, automatic dispatch, settlement, recovery or retry.
"""
from PySide6.QtCore import QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QWidget, QLabel, QPushButton, QCheckBox, QLineEdit,
    QVBoxLayout, QHBoxLayout, QPlainTextEdit,
)

from .dual_linked_queue_controller import ReviewedLinkedQueueController
from .dual_linked_queue_session import LinkedSessionReview

_DISPATCH = ("download_ready", "publication_required", "extraction_ready")
_SETTLEMENT = ("download_settlement_required", "extraction_settlement_required")
_ACTION_NAMES = {
    "download_ready": "Run reviewed download",
    "publication_required": "Publish reviewed archive",
    "extraction_ready": "Run reviewed extraction",
}


class SyntheticLinkedQueuePanel(QWidget):
    operation_completed = Signal(object)

    def __init__(self, controller, *, development_mode=False, parent=None):
        if development_mode is not True:
            raise PermissionError("Explicit development-only linked panel required.")
        if type(controller) is not ReviewedLinkedQueueController:
            raise ValueError("Exact reviewed linked controller required.")
        status = controller.status
        if (status.closed or status.operation is not None or status.pause_requested
                or status.stage != "download_ready" or status.completed_pairs != 0):
            raise ValueError("Fresh idle linked controller required.")
        super().__init__(parent)
        self._controller = controller
        self._review = None
        self._closing = False
        self.setWindowTitle("Linked archive queue — development only")
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Generated fixtures only — no real archive operations"))
        self.status_label = QLabel()
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status_label)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setMaximumBlockCount(300)
        layout.addWidget(self.details)
        self.review_button = QPushButton("Review next linked stage")
        self.run_button = QPushButton("Confirm reviewed action")
        self.pause_button = QPushButton("Pause future actions")
        self.resume_button = QPushButton("Resume — fresh review required")
        self.release_button = QPushButton("Confirm reviewed settlement")
        self.close_button = QPushButton("Close session")
        for buttons in ((self.review_button, self.run_button),
                        (self.pause_button, self.resume_button)):
            row = QHBoxLayout()
            for button in buttons:
                row.addWidget(button)
            layout.addLayout(row)
        self.run_confirmation = QCheckBox("I confirm the displayed action")
        self.stopped_confirmation = QCheckBox("I independently confirm that writes have stopped")
        self.release_confirmation = QCheckBox("I confirm release and acknowledgement for the displayed attempt")
        self.reason = QLineEdit()
        self.reason.setPlaceholderText("Independent settlement reason")
        for control in (self.run_confirmation, self.stopped_confirmation,
                        self.release_confirmation, self.reason, self.release_button,
                        self.close_button):
            layout.addWidget(control)
        self.error_label = QLabel()
        self.error_label.setWordWrap(True)
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.error_label)
        self.review_button.clicked.connect(self._review_next)
        self.run_button.clicked.connect(self._run)
        self.pause_button.clicked.connect(self._pause)
        self.resume_button.clicked.connect(self._resume)
        self.release_button.clicked.connect(self._settle)
        self.close_button.clicked.connect(self.close)
        for check in (self.run_confirmation, self.stopped_confirmation, self.release_confirmation):
            check.toggled.connect(self._refresh)
        self.reason.textChanged.connect(self._refresh)
        self._timer = QTimer(self)
        self._timer.setInterval(25)
        self._timer.timeout.connect(self._poll)
        self._timer.start()
        self._refresh()

    def _refresh(self, *_):
        s = self._controller.status
        idle = s.operation is None and not s.closed and not self._closing
        current = type(self._review) is LinkedSessionReview and self._review.stage == s.stage
        dispatch = idle and current and s.stage in _DISPATCH and not s.pause_requested
        settlement = idle and current and s.stage in _SETTLEMENT
        self.status_label.setText(f"{s.stage} | completed pairs: {s.completed_pairs} | "
                                  f"{s.operation or 'idle'} | pause: {'requested' if s.pause_requested else 'off'}")
        self.review_button.setEnabled(idle and s.stage not in ("review_required", "closed"))
        self.run_button.setText(_ACTION_NAMES.get(s.stage, "Confirm reviewed action"))
        self.run_button.setEnabled(dispatch and self.run_confirmation.isChecked())
        self.run_confirmation.setEnabled(dispatch)
        self.pause_button.setEnabled(not s.closed and not self._closing and not s.pause_requested
                                     and s.stage not in ("complete", "review_required")
                                     and s.operation not in ("close", "resume"))
        self.resume_button.setEnabled(idle and s.pause_requested
                                      and s.stage not in ("complete", "review_required"))
        self.release_button.setEnabled(settlement and self.stopped_confirmation.isChecked()
                                      and self.release_confirmation.isChecked()
                                      and bool(self.reason.text().strip()))
        for control in (self.stopped_confirmation, self.release_confirmation, self.reason):
            control.setEnabled(settlement)
        self.close_button.setEnabled(idle)

    def _clear_review(self):
        self._review = None
        self.run_confirmation.setChecked(False)
        self.stopped_confirmation.setChecked(False)
        self.release_confirmation.setChecked(False)
        self.reason.clear()

    def _submit(self, action, *args, **kwargs):
        self.error_label.clear()
        try:
            action(*args, **kwargs)
        except (ValueError, RuntimeError, PermissionError) as exc:
            self._clear_review()
            self.error_label.setText(str(exc))
            self.details.setPlainText("Operation refused. No current confirmation is authorized.")
        self._refresh()

    def _review_next(self):
        self._clear_review()
        self.details.setPlainText("Reviewing linked evidence…")
        self._submit(self._controller.review_next)

    def _run(self):
        if not self.run_button.isEnabled():
            return
        review = self._review
        self._clear_review()
        self._submit(self._controller.confirm_next, review, confirmed=True)

    def _settle(self):
        if not self.release_button.isEnabled():
            return
        review, reason = self._review, self.reason.text().strip()
        self._clear_review()
        self._submit(self._controller.confirm_settlement, review,
                     reason=reason, writes_stopped=True, confirmed=True)

    def _pause(self):
        if self._review is None or self._review.stage not in _SETTLEMENT:
            self._clear_review()
            self.details.setPlainText("Pause requested. Any earlier dispatch review is invalid.")
        self._submit(self._controller.request_pause)

    def _resume(self):
        self._clear_review()
        self.details.setPlainText("Resume requires a fresh linked stage review.")
        self._submit(self._controller.resume, confirmed=True)

    @staticmethod
    def _describe_review(review):
        plan = review.plan
        lines = [f"Review: {review.stage}", f"Pair: {review.pair_number}",
                 f"Download: {review.download_job_id or 'none'}",
                 f"Extraction: {review.extraction_job_id or 'none'}",
                 f"Journal revision: {plan.journal_revision}",
                 f"Reservation revision: {plan.reservation_revision}",
                 "Logical volume IDs and reserved byte budgets (not live free space)."]
        if review.stage in _SETTLEMENT:
            selected = review.download_job_id if review.stage.startswith("download") else review.extraction_job_id
            lines.extend(("", f"Settlement target: {selected}",
                          "Independent stopped-write attestation is required."))
        for row in plan.rows:
            job = row.job
            if job.demand.job_id not in (review.download_job_id, review.extraction_job_id):
                continue
            lines.extend(("", f"{job.kind} / {job.demand.job_id}: {job.state} ({row.status})",
                          f"Reservation: {job.reservation_id or 'none'}",
                          f"Attempt: {job.attempt_id or 'none'}",
                          f"Outcome: {job.outcome or 'none'}",
                          f"Claim: {'outstanding' if row.claim is not None else 'not outstanding'}",
                          f"FIFO revision: {row.queue_revision}"))
            for role in ("download", "output", "scratch"):
                budget = getattr(job.demand, role)
                amount = "unknown" if budget.bytes_required is None else str(budget.bytes_required)
                lines.append(f"{role}: {amount} bytes | volume {budget.volume_id}")
        if plan.blockers:
            lines.extend(("", "Planner blockers (stopped attempts require explicit settlement):"))
            lines.extend(plan.blockers[:20])
            if len(plan.blockers) > 20:
                lines.append("Additional blockers omitted.")
        return "\n".join(lines)

    @staticmethod
    def _describe_result(result):
        if result is None:
            return "No result returned."
        lines = [type(result).__name__]
        for name in ("stage", "status", "outcome", "error"):
            value = getattr(result, name, None)
            if value is not None:
                lines.append(f"{name}: {value}")
        if hasattr(result, "releases") and hasattr(result, "acknowledgements"):
            lines.extend((f"Confirmed releases: {len(result.releases)}",
                          f"Acknowledgements: {len(result.acknowledgements)}"))
        return "\n".join(lines)

    def _poll(self):
        completion = self._controller.poll()
        if completion is None:
            return
        if completion.error is not None:
            self._clear_review()
            self.error_label.setText(completion.error)
            details = "Operation failed. No current confirmation is authorized."
            if completion.last_session_result is not None:
                details += "\nLast retained result (not a new success):\n" + self._describe_result(completion.last_session_result)
            self.details.setPlainText(details)
            if completion.operation == "close":
                self._closing = False
        elif completion.operation == "review_next":
            review = completion.result
            s = self._controller.status
            if review.stage in _SETTLEMENT or (review.stage in _DISPATCH and not s.pause_requested):
                self._review = review
                self.details.setPlainText(self._describe_review(review))
            elif review.stage in _DISPATCH and s.pause_requested:
                self.details.setPlainText("Pause requested. Returned dispatch review is invalid.")
            else:
                self.details.setPlainText(self._describe_review(review))
        elif completion.operation in ("confirm_next", "confirm_settlement"):
            self.details.setPlainText(self._describe_result(completion.result) +
                                      "\nNext stage: " + completion.stage +
                                      "\nA fresh review is required before any further action.")
        if completion.stage == "review_required":
            self._clear_review()
        self._refresh()
        if self._controller.status.closed:
            self._timer.stop()
            self.close()
        self.operation_completed.emit(completion)

    def closeEvent(self, event):
        s = self._controller.status
        if s.closed:
            self._timer.stop()
            event.accept()
            return
        event.ignore()
        if self._closing:
            return
        if s.operation is not None:
            self.error_label.setText("An operation is outstanding. Pause and collect its result before closing.")
            return
        self._clear_review()
        self._closing = True
        try:
            self._controller.close()
        except (ValueError, RuntimeError, PermissionError) as exc:
            self._closing = False
            self.error_label.setText(str(exc))
        self._refresh()
