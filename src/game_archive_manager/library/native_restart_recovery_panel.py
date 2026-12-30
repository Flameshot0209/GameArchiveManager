"""Separate generated recovery process for every review and confirmation.

Only a retained locator, optional independent runtime receipt and exact reviewed
action cross the process boundary.
No discovery, live library writes, automatic dispatch or archive deletion.
"""
import json
from pathlib import Path
import sys

from PySide6.QtCore import QProcess, QTimer, Qt, Signal
from PySide6.QtWidgets import (QApplication, QCheckBox, QHBoxLayout, QLabel, QPlainTextEdit,
                               QPushButton, QVBoxLayout, QWidget)

from ..core.runtime_child import runtime_module_command
from .native_restart_recovery import NativeRecoveryTicket, _check_digest
from .native_recovery_actions import CAPACITY_STEPS, STEPS
from .native_download_recovery import TICKET_NAME as DOWNLOAD_TICKET_NAME

_LOCATOR_LIMIT = 8192
_OUTPUT_LIMIT = 65536
_TIMEOUT_MS = 30000
_MODULE = "game_archive_manager.library.native_restart_recovery"
_DOWNLOAD_MODULE = "game_archive_manager.library.native_download_recovery"
_BLOCKED_NOTICE = "Close visible reviews and collect active generated transfers or extraction before inspection."
_GUIDANCE = ("Paste the separately saved recovery locator (path and original SHA-256). "
             "For a scoped runtime, paste the independent original runtime receipt. For a workload-bound run, "
             "also paste its independently retained workload receipt. Leave fields empty only for older fixtures where applicable.")
_RECEIPT_LIMIT = 8192


def _unique_object(pairs):
    value = {}
    for key, field in pairs:
        if key in value:
            raise ValueError("Duplicate recovery JSON field.")
        value[key] = field
    return value


def _locator(text):
    if type(text) is not str or not 0 < len(text) <= _LOCATOR_LIMIT:
        raise ValueError("Enter a bounded saved recovery locator.")
    value = json.loads(text, object_pairs_hook=_unique_object)
    if (type(value) is not dict or set(value) != {"ticket", "sha256"}
            or type(value["ticket"]) is not str or not value["ticket"]
            or any(ord(c) < 32 for c in value["ticket"])):
        raise ValueError("Expected exact saved ticket path and SHA-256 JSON.")
    path = Path(value["ticket"])
    if not path.is_absolute() or str(path) != value["ticket"]:
        raise ValueError("Exact original absolute ticket path required.")
    return NativeRecoveryTicket(path, _check_digest(value["sha256"]))


def _receipt_text(text):
    # Parent validates only the bounded input; the independent child verifies
    # canonical receipt fields, original runtime identity and filesystem paths.
    if text == "":
        return None
    if type(text) is not str or not 0 < len(text) <= _RECEIPT_LIMIT:
        raise ValueError("Enter the bounded independent runtime receipt.")
    if not text.strip() or any(ord(c) < 32 for c in text):
        raise ValueError("Exact original runtime receipt required; no whitespace-only fallback.")
    value = json.loads(text, object_pairs_hook=_unique_object)
    if type(value) is not dict:
        raise ValueError("Expected independently saved runtime receipt JSON.")
    return text


def _workload_receipt_text(text):
    # A copied console line may omit the canonical final LF. Reconstruct
    # that one delimiter only; the child checks the exact digest and bytes.
    if text == "":
        return None
    if type(text) is not str or not 0 < len(text) <= _RECEIPT_LIMIT:
        raise ValueError("Enter the bounded independent workload receipt.")
    line = text[:-1] if text.endswith("\n") else text
    if not line or any(ord(c) < 32 for c in line):
        raise ValueError("Expected one exact original workload receipt line.")
    value = json.loads(line, object_pairs_hook=_unique_object)
    if type(value) is not dict or len(line) + 1 > _RECEIPT_LIMIT:
        raise ValueError("Expected bounded independently saved workload receipt JSON.")
    return line + "\n"


def _plain_label(text):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


def _step_summary(report):
    step, note = report["next_step"], report["recovery_note"]
    if note is not None and type(note) is not str:
        raise ValueError("Invalid recovery guidance.")
    if step is None:
        return [note, ""] if note else []
    if (type(step) is not dict or set(step) != {"action", "review_sha256", "reservation_id", "available_bytes"}
            or step["action"] not in STEPS or report["acknowledgement_review_sha256"] is not None
            or note is not None):
        raise ValueError("Unexpected generated recovery action.")
    _check_digest(step["review_sha256"])
    key, job = step["action"], report["job"]
    state, outcome, claim = job["state"], job["outcome"], report["claim_status"]
    expected = {
        "reserve": ("queued", "none outstanding"),
        "bind": ("queued", "unbound outstanding claim"),
        "extract": ("reserved", "matching outstanding claim"),
        "interrupt": ("started", "matching outstanding claim"),
        "settle": ("stopped", "matching outstanding claim"),
        "ack_incomplete": ("stopped", "recorded release, acknowledgement pending"),
        "retry": ("finished", "recorded release acknowledged"),
    }
    if (expected[key] != (state, claim)
            or (key == "retry" and outcome not in ("interrupted", "failed"))
            or (key == "ack_incomplete" and outcome not in ("failed", "cancelled", "interrupted"))
            or (key in ("settle", "ack_incomplete", "retry", "interrupt") and
                (report["inspection"] is None or report["inspection"]["status"] != (
                    "validated_complete" if outcome == "completed" else "review_required")))):
        raise ValueError("Action conflicts with the recorded job.")
    reservation = step["reservation_id"]
    available = step["available_bytes"]
    label, description = STEPS[key]
    lines = ["Next step — " + label, description]
    if key in CAPACITY_STEPS:
        demand = job["demand"]
        amount = demand["output"]["bytes_required"] + demand["scratch"]["bytes_required"]
        if reservation is not None or type(available) is not int or not 0 < amount <= available:
            raise ValueError("Invalid recovery capacity review.")
        lines.append(f"Generated budget: {amount:,} bytes required, {available:,} available.")
    else:
        if (not isinstance(reservation, str) or not reservation or available is not None
                or (key != "bind" and reservation != job["reservation_id"])):
            raise ValueError("Invalid recovery reservation.")
        lines.append("Reservation: " + reservation)
    return lines + [""]


def _verify_step_result(prior, report):
    """Accept only the expected durable transition, even on a normal child exit."""
    old, new = prior["job"], report["job"]
    step = prior["next_step"]
    key = step["action"]
    end, job_delta, claim_delta, claim = {
        "reserve": ("reserved", 1, 1, "matching outstanding claim"),
        "retry": ("reserved", 2, 1, "matching outstanding claim"),
        "bind": ("reserved", 1, 0, "matching outstanding claim"),
        "extract": ("stopped", 2, 0, "matching outstanding claim"),
        "interrupt": ("finished", 2, 1, "recorded release acknowledged"),
        "settle": ("finished", 1, 1, "recorded release acknowledged"),
        "ack_incomplete": ("finished", 1, 0, "recorded release acknowledged"),
    }[key]
    if (new["kind"] != old["kind"] or new["demand"] != old["demand"] or new["state"] != end
            or report["claim_status"] != claim or report["acknowledgement_review_sha256"] is not None
            or report["job_revision"] != prior["job_revision"] + job_delta
            or report["reservation_revision"] != prior["reservation_revision"] + claim_delta):
        raise ValueError("Unexpected recovery transition.")
    if end == "reserved":
        if (not new["reservation_id"] or new["outcome"] is not None or new["attempt_id"] is not None
                or new["release_revision"] is not None or report["inspection"] is not None
                or (key == "bind" and new["reservation_id"] != step["reservation_id"])
                or (key != "bind" and (new["reservation_id"] == old["reservation_id"]
                    or new["admission_revision"] != report["reservation_revision"]))):
            raise ValueError("Unexpected recovered reservation.")
    elif new["reservation_id"] != old["reservation_id"] or new["admission_revision"] != old["admission_revision"]:
        raise ValueError("Recovery changed the reviewed reservation.")
    elif end == "stopped":
        if (not new["attempt_id"] or new["release_revision"] is not None
                or new["outcome"] not in ("completed", "cancelled", "failed")
                or (report["next_step"] or {}).get("action") != "settle"):
            raise ValueError("New attempt is unconfirmed.")
    elif (new["attempt_id"] != old["attempt_id"]
          or new["outcome"] != ("interrupted" if key == "interrupt" else old["outcome"])
          or type(new["release_revision"]) is not int
          or not old["admission_revision"] < new["release_revision"] <= report["reservation_revision"]
          or (claim_delta and new["release_revision"] != report["reservation_revision"])
          or (key != "interrupt" and report["inspection"] != prior["inspection"])):
        raise ValueError("Unexpected recovery outcome.")


def _report_text(raw, ticket):
    """Describe the exact child observation; no job, claim or action objects."""
    report = json.loads(raw, object_pairs_hook=_unique_object)
    if type(report) is not dict or set(report) != {"job", "claim_status", "inspection",
                                                "job_revision", "reservation_revision",
                                                "acknowledgement_review_sha256", "next_step", "recovery_note"}:
        raise ValueError("Unexpected generated inspection response.")
    job = report["job"]
    if (job["kind"] != "extract" or job["state"] not in ("queued", "reserved", "started", "stopped", "finished", "cancelled")
            or job["outcome"] not in (None, "completed", "cancelled", "failed", "interrupted")
            or not isinstance(job["demand"]["job_id"], str)
            or not isinstance(report["claim_status"], str)
            or any(type(report[k]) is not int or report[k] < 0
                   for k in ("job_revision", "reservation_revision"))):
        raise ValueError("Unexpected recorded extraction observation.")
    lines = [
        "Historical generated observation — not live write-stop evidence.",
        "",
        "Job: " + job["demand"]["job_id"],
        "Recorded state: " + job["state"],
        "Recorded outcome: " + (job["outcome"] or "none"),
        "Logical claim: " + report["claim_status"],
        "Job revision: " + str(report["job_revision"]),
        "Reservation revision: " + str(report["reservation_revision"]),
    ]
    inspection = report["inspection"]
    if inspection is None:
        lines += ["Output inspection: no recorded extraction attempt"]
    else:
        owner = inspection["ownership"]
        if (inspection["status"] not in ("validated_complete", "review_required")
                or owner["job_id"] != job["demand"]["job_id"]
                or owner["reservation_id"] != job["reservation_id"]
                or owner["attempt_id"] != job["attempt_id"] or inspection["outcome"] != job["outcome"]):
            raise ValueError("Unexpected recorded attempt observation.")
        lines += ["Attempt: " + job["attempt_id"],
                  "Output inspection: " + inspection["status"],
                  "Generated output directory: " + inspection["folder"]]
        if inspection["reason"]:
            lines.append("Inspection detail: " + inspection["reason"])
        if inspection["status"] == "validated_complete":
            lines += ["Verified archive SHA-256: " + inspection["archive_sha256"],
                      "Verified members: " + str(inspection["member_count"]),
                      "Verified bytes: " + str(inspection["byte_count"])]
    review = report["acknowledgement_review_sha256"]
    if report["claim_status"] == "conflicting recorded release":
        lines += ["", "The release record conflicts with the job history.",
                  "Keep the saved locator and review both records. Acknowledgement is blocked."]
    if review is not None:
        _check_digest(review)
        if (job["state"] != "stopped" or job["outcome"] != "completed"
                or report["claim_status"] != "recorded release, acknowledgement pending"
                or inspection is None or inspection["status"] != "validated_complete"):
            raise ValueError("Unexpected acknowledgement eligibility.")
        lines += ["", "Eligible for acknowledgement only: the existing release and completed output were verified.",
                  "Confirm independently that writes have stopped, then explicitly acknowledge.",
                  "No new capacity release or extraction will occur."]
    lines += ["", "Locator: " + str(ticket.path), "Saved SHA-256: " + ticket.sha256, "",
              "No release, settlement, resumption or file removal authorized."]
    return "\n".join(_step_summary(report) + lines), review, report


def _download_report(raw, ticket):
    row = json.loads(raw, object_pairs_hook=_unique_object)
    states = {"transferring": (None, "progress"), "cancelled": ("cancel",), "failed": ("fail",),
              "verification_pending": ("complete",), "extraction_intent_ready": ("complete",),
              "extraction_queue_prepared": ("complete",), "extraction_queued": ("complete",)}
    if (type(row) is not dict or set(row) != {"flag_id", "transfer_id", "status", "session_open", "revision",
                                        "last_sequence", "last_action", "recorded_bytes", "expected_bytes",
                                        "file_observation", "directory", "queue_observation"}
            or row["status"] not in states or row["last_action"] not in states[row["status"]]
            or type(row["session_open"]) is not bool
            or any(type(row[k]) is not int or row[k] < 0 for k in
                   ("revision", "last_sequence", "recorded_bytes", "expected_bytes"))
            or not 0 <= row["recorded_bytes"] <= row["expected_bytes"]
            or not row["expected_bytes"]
            or (row["last_sequence"] == 0) != (row["last_action"] is None)
            or not all(type(row[k]) is str and row[k] for k in ("flag_id", "transfer_id"))
            or row["directory"] != str(ticket.path.parent)
            or row["file_observation"] not in (("matches_plan", "differs_or_unavailable")
                if row["last_action"] == "complete" else ("not_inspected",))
            or (row["last_action"] == "complete" and row["recorded_bytes"] != row["expected_bytes"])):
        raise ValueError("Unexpected historical download observation.")
    queue = row["queue_observation"]
    if type(queue) is not dict:
        raise ValueError("Unexpected historical queue observation.")
    status = queue.get("status")
    bound = row["status"] in ("extraction_queue_prepared", "extraction_queued")
    review = None
    if status in ("not_prepared", "locator_unavailable", "review_required"):
        if (set(queue) != {"status"} or (status == "not_prepared") == bound):
            raise ValueError("Unexpected missing queue evidence.")
        queue_lines = [{"not_prepared": "No extraction queue prepared.",
                        "locator_unavailable": "Original queue locator unavailable; recorded decision only.",
                        "review_required": "Queue evidence differs or is unavailable; reconciliation required."}[status]]
    else:
        if (not bound or set(queue) != {"status", "job_id", "job_state", "job_outcome", "queue_revision",
                                         "reservation_revision", "acknowledgement_review_sha256"}
                or status not in ("not_inserted", "committed_awaiting_ack", "acknowledged")
                or (row["status"] == "extraction_queued") != (status == "acknowledged")
                or not isinstance(queue["job_id"], str) or not queue["job_id"]
                or any(type(queue[k]) is not int or queue[k] < 0 for k in ("queue_revision", "reservation_revision"))
                or queue["job_state"] not in (None, "queued", "reserved", "started", "stopped", "finished", "cancelled")
                or queue["job_outcome"] not in (None, "completed", "cancelled", "failed", "interrupted")
                or (status == "not_inserted") != (queue["job_state"] is None)):
            raise ValueError("Unexpected historical extraction queue evidence.")
        queue_lines = ["Queue receipt: " + status, "Job: " + queue["job_id"],
                       "Recorded job state: " + (queue["job_state"] or "not inserted"),
                       "Recorded job outcome: " + (queue["job_outcome"] or "none"),
                       "Job revision: " + str(queue["queue_revision"]),
                       "Reservation revision: " + str(queue["reservation_revision"])]
        review = queue["acknowledgement_review_sha256"]
        if review is not None:
            _check_digest(review)
            if (status != "committed_awaiting_ack" or queue["job_state"] != "queued"
                    or queue["job_outcome"] is not None or row["session_open"]
                    or row["file_observation"] != "matches_plan"):
                raise ValueError("Unexpected queue acknowledgement eligibility.")
            queue_lines += ["Eligible to acknowledge the exact existing queue event only. No new job, "
                            "reservation, extraction or verification will occur."]
    file_detail = {
        "not_inspected": "File bytes not inspected; partial output is not verified.",
        "matches_plan": "Current bounded file bytes match the recorded plan (not verification or adoption).",
        "differs_or_unavailable": "File differs from the plan or is unavailable; reconciliation required.",
    }[row["file_observation"]]
    lines = ["Historical generated download — not live request or stopped-write evidence.", "",
             "Recorded state: " + row["status"], "Transfer: " + row["transfer_id"],
             "Last recorded callback: " + (row["last_action"] or "none"),
             f"Recorded bytes: {row['recorded_bytes']:,} (planned {row['expected_bytes']:,}; not browser-reported total)",
             "Recorded review window: " + ("open" if row["session_open"] else "closed"),
             "Decision revision: " + str(row["revision"]), file_detail, "", *queue_lines, "",
             "Directory: " + row["directory"], "Locator: " + str(ticket.path),
             "Saved SHA-256: " + ticket.sha256, "",
             "Inspection is read-only. Only a separately confirmed existing acknowledgement may change the decision. "
             "No resume, verification, queue admission, extraction, or file removal authorized."]
    return "\n".join(lines), review, row


class NativeRestartRecoveryPanel(QWidget):
    """One operation at a time with explicit, single-use confirmation."""
    activity_changed = Signal(bool)

    def __init__(self, *, development_mode=False, parent=None):
        if development_mode is not True:
            raise PermissionError("Explicit generated-only restart inspection panel required.")
        super().__init__(parent)
        self._process = None
        self._ticket = self._submitted = None
        self._input_revision = 0
        self._out = self._err = bytearray()
        self._failure = None
        self._blocked = False
        self._review = None
        self._ack_context = None
        self._acknowledging = False
        self._step = self._active_step = None
        self._cancel_requested = False
        self._stderr_offset = 0
        layout = QVBoxLayout(self)
        layout.addWidget(_plain_label(_GUIDANCE))
        self.locator = QPlainTextEdit()
        self.locator.setPlaceholderText('{"ticket":"…","sha256":"…"}')
        self.locator.setMaximumHeight(105)
        self.locator.setAccessibleName("Saved generated recovery locator")
        self.locator.textChanged.connect(self._edited)
        layout.addWidget(self.locator)
        layout.addWidget(_plain_label("Independent runtime receipt (scoped recovery only)"))
        self.runtime_receipt = QPlainTextEdit()
        self.runtime_receipt.setPlaceholderText("Paste the separately retained original runtime receipt.")
        self.runtime_receipt.setMaximumHeight(80)
        self.runtime_receipt.setAccessibleName("Independent generated runtime receipt")
        self.runtime_receipt.textChanged.connect(self._edited)
        layout.addWidget(self.runtime_receipt)
        layout.addWidget(_plain_label("Independent workload receipt (bound generated run only)"))
        self.workload_receipt = QPlainTextEdit()
        self.workload_receipt.setPlaceholderText("Paste the separately saved workload receipt, not another runtime's gate.")
        self.workload_receipt.setMaximumHeight(70)
        self.workload_receipt.setAccessibleName("Independent generated workload receipt")
        self.workload_receipt.textChanged.connect(self._edited)
        layout.addWidget(self.workload_receipt)
        buttons = QHBoxLayout()
        self.paste_button = QPushButton("Paste saved locator")
        self.paste_button.clicked.connect(self.paste_locator)
        self.paste_receipt_button = QPushButton("Paste runtime receipt")
        self.paste_receipt_button.clicked.connect(self.paste_runtime_receipt)
        self.paste_workload_button = QPushButton("Paste workload receipt")
        self.paste_workload_button.clicked.connect(self.paste_workload_receipt)
        self.inspect_button = QPushButton("Inspect retained evidence")
        self.inspect_button.clicked.connect(self.inspect)
        buttons.addWidget(self.paste_button)
        buttons.addWidget(self.paste_receipt_button)
        buttons.addWidget(self.paste_workload_button)
        buttons.addWidget(self.inspect_button)
        buttons.addStretch()
        layout.addLayout(buttons)
        self.status = _plain_label("")
        layout.addWidget(self.status)
        self.report = QPlainTextEdit()
        self.report.setReadOnly(True)
        self.report.setAccessibleName("Historical generated recovery observation")
        self.report.setPlaceholderText("No evidence inspected.")
        layout.addWidget(self.report, 1)
        self.stopped_writes = QCheckBox("I independently confirmed that writes to this generated attempt have stopped")
        self.stopped_writes.toggled.connect(self._update_controls)
        layout.addWidget(self.stopped_writes)
        self.acknowledge_button = QPushButton("Acknowledge existing release only")
        self.acknowledge_button.clicked.connect(self.acknowledge)
        layout.addWidget(self.acknowledge_button)
        self.confirm_step = QCheckBox()
        self.confirm_step.toggled.connect(self._update_controls)
        layout.addWidget(self.confirm_step)
        self.step_button = QPushButton()
        self.step_button.clicked.connect(self.run_step)
        layout.addWidget(self.step_button)
        self.cancel_button = QPushButton("Cancel new extraction")
        self.cancel_button.clicked.connect(self.cancel_extraction)
        layout.addWidget(self.cancel_button)
        layout.addWidget(_plain_label("Inspection is read-only. Each action needs separate confirmation. "
                                      "Generated files stay in their original checked folders."))
        self._deadline = QTimer(self)
        self._deadline.setSingleShot(True)
        self._deadline.timeout.connect(self._timed_out)
        self._update_controls()

    @property
    def busy(self):
        return self._process is not None

    def set_blocked(self, blocked):
        self._blocked = bool(blocked)
        if self._blocked and not self.busy:
            self._clear_review()
        if not self.busy and self._blocked:
            self.status.setText(_BLOCKED_NOTICE)
        elif self.status.text() == _BLOCKED_NOTICE:
            self.status.clear()
        self._update_controls()

    def _clear_review(self):
        self._review = self._step = None
        self.stopped_writes.setChecked(False)
        self.confirm_step.setChecked(False)

    def _update_controls(self, *_):
        self.locator.setReadOnly(self.busy)
        self.runtime_receipt.setReadOnly(self.busy)
        self.workload_receipt.setReadOnly(self.busy)
        self.paste_button.setEnabled(not self.busy)
        self.paste_receipt_button.setEnabled(not self.busy)
        self.paste_workload_button.setEnabled(not self.busy)
        self.inspect_button.setEnabled(not self.busy and not self._blocked
                                      and bool(self.locator.toPlainText().strip()))
        eligible = not self.busy and not self._blocked and self._review is not None
        available = not self.busy and not self._blocked and self._step is not None
        extracting = self.busy and self._active_step is not None and self._active_step[1] == "extract"
        self.cancel_button.setVisible(extracting)
        self.cancel_button.setEnabled(extracting and not self._cancel_requested)
        self.confirm_step.setVisible(available)
        self.step_button.setVisible(available)
        self.confirm_step.setEnabled(available)
        self.step_button.setEnabled(available and self.confirm_step.isChecked())
        if available:
            key = self._step[1]
            self.step_button.setText(STEPS[key][0])
            self.confirm_step.setText("I verified writes have stopped and approve this storage budget"
                                      if key in CAPACITY_STEPS else
                                      "I independently verified that writes have stopped for this job")
        if eligible:
            download = "queue_observation" in self._review[2]
            self.acknowledge_button.setText("Acknowledge existing queue event only" if download else
                                            "Acknowledge existing release only")
            self.stopped_writes.setText("I independently confirmed writes to this generated download have stopped"
                                        if download else "I independently confirmed that writes to this generated attempt have stopped")
        self.stopped_writes.setVisible(eligible)
        self.acknowledge_button.setVisible(eligible)
        self.stopped_writes.setEnabled(eligible)
        self.acknowledge_button.setEnabled(eligible and self.stopped_writes.isChecked())

    def _edited(self):
        self._input_revision += 1
        self._clear_review()
        self.report.clear()
        if not self.busy:
            self.status.setText(_BLOCKED_NOTICE if self._blocked else "")
        self._update_controls()

    def paste_locator(self):
        if not self.busy:
            self.locator.setPlainText(QApplication.clipboard().text())

    def paste_runtime_receipt(self):
        if not self.busy:
            self.runtime_receipt.setPlainText(QApplication.clipboard().text())

    def paste_workload_receipt(self):
        if not self.busy:
            self.workload_receipt.setPlainText(QApplication.clipboard().text())

    def _input_context(self):
        return (self.locator.toPlainText(), self.runtime_receipt.toPlainText(),
                self.workload_receipt.toPlainText(), self._input_revision)

    def inspect(self):
        return self._start()

    def acknowledge(self):
        if self.busy or self._blocked or self._review is None or not self.stopped_writes.isChecked():
            return False
        return self._start(ack=self._review)

    def run_step(self):
        if self.busy or self._blocked or self._step is None or not self.confirm_step.isChecked():
            return False
        return self._start(step=self._step)

    def cancel_extraction(self):
        if (not self.busy or self._active_step is None or self._active_step[1] != "extract"
                or self._cancel_requested):
            return False
        if self._process.write(b"C") != 1:
            self.status.setText("Cancellation could not be sent. Wait for the recorded outcome.")
            return False
        self._cancel_requested = True
        self.status.setText("Cancellation requested. Waiting for the recorded outcome…")
        self._update_controls()
        return True

    def _start(self, *, ack=None, step=None):
        if self.busy:
            return False
        self._clear_review()
        self.report.clear()
        if self._blocked:
            self.status.setText(_BLOCKED_NOTICE)
            return False
        submitted = self._input_context()
        try:
            ticket = _locator(submitted[0])
        except (ValueError, TypeError, RecursionError) as exc:
            self.status.setText("Locator refused: " + str(exc))
            return False
        try:
            receipt = _receipt_text(submitted[1])
        except (ValueError, TypeError, RecursionError) as exc:
            self.status.setText("Runtime receipt refused: " + str(exc))
            return False
        try:
            workload = _workload_receipt_text(submitted[2])
        except (ValueError, TypeError, RecursionError) as exc:
            self.status.setText("Workload receipt refused: " + str(exc))
            return False
        if any(item is not None and item[0] != submitted for item in (ack, step)):
            self.status.setText("Locator or independent receipt changed; inspect again.")
            return False
        download = ticket.path.name == DOWNLOAD_TICKET_NAME
        if download and (step is not None or (ack is not None and "queue_observation" not in ack[2])):
            self.status.setText("Unexpected action for download locator.")
            return False
        args = ["--development-mode",
                "--ticket", str(ticket.path), "--sha256", ticket.sha256]
        if receipt is not None:
            args += ["--runtime-receipt", receipt]
        if workload is not None:
            args += ["--workload-receipt", workload]
        if ack is not None:
            args += ["--acknowledge-queue" if download else "--acknowledge-release", "--review-sha256", ack[1], "--writes-stopped"]
        elif step is not None:
            key = step[1]
            args += ["--confirm-recovery", key, "--review-sha256", step[2]["next_step"]["review_sha256"],
                     "--writes-stopped"]
            if key in CAPACITY_STEPS:
                args.append("--authorize-fixture-capacity")
            if key == "extract":
                args.append("--interactive-extraction")
        try:
            program, child_args = runtime_module_command(_DOWNLOAD_MODULE if download else _MODULE, args)
        except (ValueError, OSError) as exc:
            self.status.setText("Generated recovery child refused: " + str(exc))
            return False
        self._acknowledging = ack is not None
        self._ack_context = ack
        self._active_step = step
        self._cancel_requested = False
        self._stderr_offset = 0
        process = QProcess(self)
        process.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
        process.readyReadStandardOutput.connect(self._read_output)
        process.readyReadStandardError.connect(self._read_error)
        process.errorOccurred.connect(self._process_error)
        process.finished.connect(self._finished)
        self._process = process
        self._ticket, self._submitted = ticket, submitted
        self._out, self._err = bytearray(), bytearray()
        self._failure = None
        self.status.setText("Recording exact historical acknowledgement in a separate process…"
                            if self._acknowledging else "Inspecting exact generated evidence in a separate process…")
        if step is not None:
            self.status.setText(STEPS[step[1]][0] + " — checking retained evidence…")
        self._update_controls()
        self.activity_changed.emit(True)
        self._deadline.start(_TIMEOUT_MS)
        process.start(program, child_args)
        return True

    def _read(self, channel):
        process = self._process
        if self.sender() not in (None, process) or process is None:
            return
        chunk = bytes(process.readAllStandardOutput() if channel == "out" else process.readAllStandardError())
        if self._failure is not None:
            return
        if len(self._out) + len(self._err) + len(chunk) > _OUTPUT_LIMIT:
            self._fail_running("Inspection response exceeds the allowed size.")
            return
        (self._out if channel == "out" else self._err).extend(chunk)

    def _read_output(self):
        self._read("out")

    def _read_error(self):
        self._read("err")
        if self._active_step is None or self._active_step[1] != "extract" or self._cancel_requested:
            return
        while (end := self._err.find(b"\n", self._stderr_offset)) >= 0:
            line = self._err[self._stderr_offset:end]
            self._stderr_offset = end + 1
            if not line.startswith(b"GAM-PROGRESS "):
                continue
            try:
                row = json.loads(line[len(b"GAM-PROGRESS "):])
                done, total = row["bytes_completed"], row["bytes_total"]
                job = self._active_step[2]["job"]
                if (type(done) is int and type(total) is int and 0 <= done <= total
                        and total == job["demand"]["output"]["bytes_required"]
                        and row["ownership"]["job_id"] == job["demand"]["job_id"]
                        and row["ownership"]["reservation_id"] == job["reservation_id"]):
                    self.status.setText(f"Extracting generated files… {done:,} of {total:,} bytes")
            except (KeyError, TypeError, ValueError, RecursionError):
                continue  # Progress is advisory. Only the final journal report confirms an outcome.

    def _fail_running(self, message):
        process = self._process
        if process is None:
            return
        if self._failure is None:
            self._failure = message
        if process.state() != QProcess.ProcessState.NotRunning:
            process.kill()

    def _timed_out(self):
        self._fail_running("Inspection timed out; no observation issued.")

    def _process_error(self, error):
        process = self._process
        if self.sender() is not process:
            return
        if error == QProcess.ProcessError.FailedToStart:
            self._collect("Could not start the separate inspection process.")
        else:
            self._fail_running("Separate inspection process failed.")

    def _finished(self, code, status):
        process = self._process
        if self.sender() is not process:
            return
        self._read_output()
        self._read_error()
        if self._failure is not None:
            self._collect(self._failure)
        elif code != 0 or status != QProcess.ExitStatus.NormalExit:
            detail = " ".join(line for line in self._err.decode("utf-8", errors="replace").splitlines()
                              if not line.startswith("GAM-PROGRESS "))[:500]
            self._collect(detail or "Inspection process refused or failed.")
        elif self._input_context() != self._submitted:
            self._collect("Locator or independent receipt changed during inspection; inspect again.")
        else:
            try:
                if self._ticket.path.name == DOWNLOAD_TICKET_NAME:
                    observation, review, report = _download_report(self._out.decode("utf-8"), self._ticket)
                    if self._acknowledging:
                        prior = self._ack_context[2]
                        queue = {**prior["queue_observation"], "status": "acknowledged",
                                 "acknowledgement_review_sha256": None}
                        expected = {**prior, "status": "extraction_queued", "revision": prior["revision"] + 1,
                                    "queue_observation": queue}
                        if report != expected or review is not None:
                            raise ValueError("Unexpected queue acknowledgement; inspect again.")
                    elif review is not None and not self._blocked:
                        self._review = (self._submitted, review, report)
                    self._collect(None, observation, report)
                    return
                observation, review, report = _report_text(self._out.decode("utf-8"), self._ticket)
                if self._active_step is not None:
                    _verify_step_result(self._active_step[2], report)
                if self._acknowledging:
                    prior = self._ack_context[2]
                    expected = {**prior["job"], "state": "finished",
                                "release_revision": report["job"]["release_revision"]}
                    if (report["job"] != expected or report["claim_status"] != "recorded release acknowledged"
                            or report["job_revision"] != prior["job_revision"] + 1
                            or report["reservation_revision"] != prior["reservation_revision"]
                            or report["inspection"] != prior["inspection"] or review is not None
                            or type(report["job"]["release_revision"]) is not int
                            or not prior["job"]["admission_revision"] < report["job"]["release_revision"] <= prior["reservation_revision"]):
                        raise ValueError("Unexpected acknowledgement response; inspect again.")
            except (ValueError, KeyError, TypeError, RecursionError) as exc:
                self._collect("Inspection response refused: " + str(exc))
            else:
                if not self._acknowledging and review is not None and not self._blocked:
                    self._review = (self._submitted, review, report)
                if report["next_step"] is not None and not self._blocked:
                    self._step = (self._submitted, report["next_step"]["action"], report)
                self._collect(None, observation, report)

    def _collect(self, error, observation=None, report=None):
        process = self._process
        self._deadline.stop()
        self._process = self._ticket = self._submitted = None
        self._out, self._err = bytearray(), bytearray()
        self._failure = None
        ack = self._acknowledging
        download_ack = ack and self._ack_context is not None and "queue_observation" in self._ack_context[2]
        self._acknowledging = False
        self._ack_context = None
        step = self._active_step
        self._active_step = None
        self.report.setPlainText(observation or "")
        if step is not None:
            if error:
                self.status.setText("Recovery not confirmed. Inspect the saved locator again. " + error)
            else:
                job = report["job"]
                message = {
                    "reserve": "Reservation confirmed. Extraction has not started.",
                    "bind": "Linked the existing reservation without reserving again.",
                    "retry": "Queued a fresh attempt and reserved storage. Earlier files are unchanged.",
                    "extract": f"New extraction recorded as {job['outcome']}. Review storage release separately.",
                    "interrupt": "Interrupted attempt closed. Partial files are retained and unverified.",
                    "settle": f"Storage released. Recorded outcome: {job['outcome']}.",
                    "ack_incomplete": "Existing release recorded. No storage was released again.",
                }[step[1]]
                self.status.setText(message)
        elif ack:
            self.status.setText("Acknowledgement not confirmed; inspect retained evidence again. " + error if error else
                                "Existing queue event acknowledged; no new job or claim." if download_ack else
                                "Existing release acknowledged; no capacity was released again.")
        else:
            self.status.setText("Inspection refused: " + error if error else
                                "Historical observation recorded for the supplied locator.")
        self._update_controls()
        process.deleteLater()
        self.activity_changed.emit(False)

    def closeEvent(self, event):
        if self.busy:
            self.status.setText("Wait for the separate inspection process to stop before closing.")
            event.ignore()
        else:
            event.accept()

