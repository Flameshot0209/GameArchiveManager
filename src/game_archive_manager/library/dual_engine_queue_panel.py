"""Standalone development-only Qt panel for explicit synthetic queue controls.

Construct only with an existing reviewed synthetic controller on its owner
thread. Poll completed operations on the Qt event loop; never run file I/O
or durable transitions on the UI thread. No startup wiring or production
activation. Closing refuses outstanding work and never releases storage.
"""
from collections import Counter

from PySide6.QtCore import QTimer, Qt, Signal
from PySide6.QtWidgets import (
    QWidget, QLabel, QPushButton, QCheckBox, QLineEdit,
    QVBoxLayout, QHBoxLayout, QPlainTextEdit,
)

from .dual_engine_controller import ReviewedQueueController
from .dual_engine_queue_session import QueueReview
from .dual_engine_settlement import SettlementPreview


class SyntheticQueuePanel(QWidget):
    operation_completed = Signal(object)

    def __init__(self, controller, *, development_mode=False, parent=None):
        if development_mode is not True:
            raise PermissionError("Explicit development-only queue panel required.")
        if type(controller) is not ReviewedQueueController:
            raise ValueError("Exact reviewed queue controller required.")
        status = controller.status
        if status.closed or status.operation is not None or status.phase != "ready":
            raise ValueError("Exact idle ready controller required.")
        super().__init__(parent)
        self._controller = controller
        self._review = None
        self._settlement = None
        self._closing = False
        self.setWindowTitle("Synthetic queue controls — development only")
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel("Development fixtures only — no real archive operations"))
        self.status_label = QLabel()
        layout.addWidget(self.status_label)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setMaximumBlockCount(200)
        layout.addWidget(self.details)
        self.review_button = QPushButton("Review next batch")
        self.run_button = QPushButton("Run reviewed batch")
        self.pause_button = QPushButton("Pause future batches")
        self.resume_button = QPushButton("Resume (review required)")
        self.settlement_button = QPushButton("Review settlement")
        self.release_button = QPushButton("Confirm settlement")
        self.close_button = QPushButton("Close session")
        for buttons in ((self.review_button, self.run_button),
                        (self.pause_button, self.resume_button),
                        (self.settlement_button, self.release_button)):
            row = QHBoxLayout()
            for button in buttons:
                row.addWidget(button)
            layout.addLayout(row)
        self.run_confirmation = QCheckBox("I confirm the displayed batch")
        self.stopped_confirmation = QCheckBox("I independently confirm that writes have stopped")
        self.release_confirmation = QCheckBox("I confirm the displayed reservation releases")
        self.reason = QLineEdit()
        self.reason.setPlaceholderText("Settlement reason")
        for control in (self.run_confirmation, self.stopped_confirmation,
                        self.release_confirmation, self.reason, self.close_button):
            layout.addWidget(control)
        self.error_label = QLabel()
        self.error_label.setWordWrap(True)
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.error_label)
        self.review_button.clicked.connect(self._review_next)
        self.run_button.clicked.connect(self._run)
        self.pause_button.clicked.connect(self._pause)
        self.resume_button.clicked.connect(self._resume)
        self.settlement_button.clicked.connect(self._review_settlement)
        self.release_button.clicked.connect(self._settle)
        self.close_button.clicked.connect(self.close)
        for check in (self.run_confirmation, self.stopped_confirmation,
                      self.release_confirmation):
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
        ready = idle and s.phase == "ready"
        awaiting = idle and s.phase == "awaiting_settlement"
        self.status_label.setText(
            f"{s.phase} | batches: {s.batch_count} | "
            f"{s.operation or 'idle'} | pause: {'requested' if s.pause_requested else 'off'}")
        self.review_button.setEnabled(ready)
        self.run_button.setEnabled(
            ready and not s.pause_requested and type(self._review) is QueueReview
            and self._review.status == "ready" and self.run_confirmation.isChecked())
        self.pause_button.setEnabled(not s.closed and not self._closing
                                     and not s.pause_requested)
        self.resume_button.setEnabled(ready and s.pause_requested)
        self.settlement_button.setEnabled(awaiting)
        self.release_button.setEnabled(
            awaiting and type(self._settlement) is SettlementPreview
            and self.stopped_confirmation.isChecked()
            and self.release_confirmation.isChecked() and bool(self.reason.text().strip()))
        self.close_button.setEnabled(idle)
        self.run_confirmation.setEnabled(ready and self._review is not None)
        for widget in (self.stopped_confirmation, self.release_confirmation, self.reason):
            widget.setEnabled(awaiting and self._settlement is not None)

    def _submit(self, action, *args, **kwargs):
        self.error_label.clear()
        try:
            action(*args, **kwargs)
        except (ValueError, RuntimeError, PermissionError) as exc:
            self.error_label.setText(str(exc))
        self._refresh()

    def _clear_batch(self):
        self._review = None
        self.run_confirmation.setChecked(False)

    def _clear_settlement(self):
        self._settlement = None
        self.stopped_confirmation.setChecked(False)
        self.release_confirmation.setChecked(False)
        self.reason.clear()

    def _review_next(self):
        self._clear_batch()
        self.details.setPlainText("Reviewing current queue evidence…")
        self._submit(self._controller.review_next)

    def _run(self):
        if not self.run_button.isEnabled():
            return
        review = self._review
        self._clear_batch()
        self._submit(self._controller.run_next, review, confirmed=True)

    def _pause(self):
        self._clear_batch()
        if self._controller.status.phase == "ready":
            self.details.setPlainText("Pause requested; any earlier batch review is invalid.")
        self._submit(self._controller.request_pause)

    def _resume(self):
        self._clear_batch()
        self.details.setPlainText("Resume requires a fresh batch review.")
        self._submit(self._controller.resume, confirmed=True)

    def _review_settlement(self):
        self._clear_settlement()
        self.details.setPlainText("Reviewing current stopped-attempt evidence…")
        self._submit(self._controller.review_settlement)

    def _settle(self):
        if not self.release_button.isEnabled():
            return
        preview, reason = self._settlement, self.reason.text().strip()
        self._clear_settlement()
        self._submit(self._controller.confirm_settlement, preview,
                     reason=reason, writes_stopped=True, confirmed=True)

    @staticmethod
    def _describe_review(review):
        """Render only the issued immutable advisory evidence; no live reads."""
        plan = review.plan
        lines = [
            f"Review: {review.status}",
            f"Batch: {review.batch_number}",
            f"Journal revision: {plan.journal_revision}",
            f"Reservation revision: {plan.reservation_revision}",
            "Logical volume IDs and reserved byte budgets (not live free space).",
        ]
        for row in plan.proposed:
            job = row.job
            lines.extend((
                "",
                f"Proposed: {job.kind} / {job.demand.job_id}",
                f"Reservation: {job.reservation_id}",
                f"FIFO revision: {row.queue_revision}",
            ))
            for role in ("download", "output", "scratch"):
                budget = getattr(job.demand, role)
                amount = "unknown" if budget.bytes_required is None else str(budget.bytes_required)
                lines.append(f"{role}: {amount} bytes | volume {budget.volume_id}")
        waiting = Counter(row.status for row in plan.rows if row.status != "proposed")
        if waiting:
            lines.append("")
            lines.append("Other queue states:")
            lines.extend(f"{state}: {count}" for state, count in sorted(waiting.items()))
        if plan.blockers:
            lines.append("")
            lines.append(f"Reconciliation blockers: {len(plan.blockers)}")
            lines.extend(plan.blockers[:20])
            if len(plan.blockers) > 20:
                lines.append("Additional blockers omitted; reconciliation required.")
        return "\n".join(lines)

    def _poll(self):
        result = self._controller.poll()
        if result is None:
            return
        if result.error is not None:
            self.error_label.setText(result.error)
            self.details.setPlainText("Operation failed. No current confirmation is authorized by this display.")
            if result.operation == "close":
                self._closing = False
        elif result.operation == "review_next":
            review = result.result
            self.details.setPlainText(self._describe_review(review))
            if review.status == "ready" and not self._controller.status.pause_requested:
                self._review = review
        elif result.operation == "run_next":
            self.details.setPlainText("\n".join(
                f"{a.kind} / {a.job_id}: "
                f"{a.error or (a.result.outcome if a.result is not None else 'unresolved')}"
                for a in result.result.attempts))
        elif result.operation == "review_settlement":
            self._settlement = result.result
            self.details.setPlainText("\n".join(
                f"{i.kind} / {i.ownership.job_id}: {i.outcome}; "
                f"reservation {i.ownership.reservation_id}; "
                f"attempt {i.ownership.attempt_id}; stop revision {i.stop_revision}; "
                f"{'release pending' if i.release_pending else 'acknowledgement pending'}"
                for i in self._settlement.items))
        elif result.operation == "confirm_settlement":
            self.details.setPlainText(
                f"Confirmed releases: {len(result.result.releases)}\n"
                f"Acknowledgements: {len(result.result.acknowledgements)}")
        if result.phase == "review_required":
            self._clear_batch()
            self._clear_settlement()
        self._refresh()
        if self._controller.status.closed:
            self._timer.stop()
            self.close()
        self.operation_completed.emit(result)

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
        self._clear_batch()
        self._clear_settlement()
        self._closing = True
        try:
            self._controller.close()
        except (ValueError, RuntimeError, PermissionError) as exc:
            self._closing = False
            self.error_label.setText(str(exc))
        self._refresh()
