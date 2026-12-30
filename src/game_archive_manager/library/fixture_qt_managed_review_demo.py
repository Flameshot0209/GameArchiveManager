"""Isolated interactive native QtWebEngine generated review demonstration.

Launch with:
    python -m game_archive_manager.library.fixture_qt_managed_review_demo --development-mode

Only generated local bytes and disposable journals. No actual source browsing,
game files or production downloads. Explicit generated-only storage and extraction controls.
"""
from contextlib import ExitStack
from dataclasses import replace
import json
import sqlite3

from PySide6.QtCore import QCoreApplication, QEvent, QObject, Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QHBoxLayout,
    QLabel, QProgressBar, QPushButton, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget, QHeaderView)

from ..core.runtime_run import checked_run
from ..core.runtime_workload_gate import optional_workload_admission
from .fixture_managed_review_demo import GeneratedManagedReviewDemo
from .fixture_managed_review import ManagedReviewProgress
from .fixture_qt_download import FixtureQtDownload
from .native_extraction_coordinator import NativeExtractionCoordinator
from .native_extraction_controller import NativeExtractionController
from .fixture_qt_review_window import GeneratedSourceReviewWindow

_DEV = {"development_mode": True}
_CONFIRM = {"confirmed": True}
_ERRORS = (ValueError, PermissionError, RuntimeError, OSError, sqlite3.Error)


def scoped_native_limit(profile):
    """Qualified generated-workspace admission ceiling, not a process-wide RAM cap."""
    if profile == "conservative":
        return 1
    if profile == "balanced":
        return 2
    raise ValueError("Performance profile is not qualified for the generated native workspace.")


_PHASE = {
    "prepared": "Native start not confirmed", "review_loading": "Loading generated review page",
    "review_ready": "Awaiting visible link authorization", "awaiting_request": "Awaiting native request",
    "active": "Native request active", "completed": "Native file matched",
    "cancelled": "Native cancellation recorded", "failed": "Native request failed",
    "refused": "Native request refused", "deferred": "Review deferred",
    "reconciliation_required": "Reconciliation required",
}


def _same_live_transfer(displayed, current, request):
    """Match immutable review evidence and allow only monotonic callback progress."""
    old, new = displayed.callback, current.callback
    a, b = displayed.row, current.row
    if (old is None or new is None or displayed.reconciliation_required or current.reconciliation_required
            or old.reconciliation_required or new.reconciliation_required
            or not displayed.page_registered or not current.page_registered
            or old.request is not request or new.request is not request
            or old.phase != "started" or new.phase != "started"
            or old.last_action not in (None, "progress") or new.last_action not in (None, "progress")
            or a.flag.status != "transferring" or b.flag.status != "transferring"
            or a.revision != old.journal_revision or b.revision != new.journal_revision
            or a.revision > b.revision):
        return False
    before, after = a.flag.transfer, b.flag.transfer
    if (before is None or after is None or before.stream is None or after.stream is None
            or before.stream.identity != after.stream.identity
            or before.stream.last_sequence != old.last_sequence
            or after.stream.last_sequence != new.last_sequence
            or before.received_bytes != old.recorded_bytes or after.received_bytes != new.recorded_bytes
            or new.last_sequence < old.last_sequence or new.recorded_bytes < old.recorded_bytes
            or (old.reported_total_bytes is not None and old.reported_total_bytes != new.reported_total_bytes)):
        return False
    if new.last_sequence == old.last_sequence:
        if before != after or replace(old, journal_revision=new.journal_revision) != new:
            return False
    elif (b.revision <= a.revision or new.last_action != "progress"
          or replace(before, received_bytes=after.received_bytes,
                     stream=replace(before.stream, last_signal=after.stream.last_signal)) != after
          or replace(old, journal_revision=new.journal_revision, recorded_bytes=new.recorded_bytes,
                     reported_total_bytes=new.reported_total_bytes, last_sequence=new.last_sequence,
                     last_action=new.last_action) != new):
        return False
    # A changed open-session status, candidate, plan or saved evidence is not
    # a progress-only change. Compare all remaining fields, not just IDs.
    return replace(a, revision=b.revision, flag=replace(a.flag, transfer=after)) == b


class NativeManagedReviewDemo(QObject):
    """Own exactly one native session for each prepared generated review."""
    changed = Signal()

    def __init__(self, *, runtime_run=None, development_mode=False, resource_gate=None):
        if development_mode is not True:
            raise PermissionError("Explicit generated native browser demonstration required.")
        super().__init__()
        scope = None if runtime_run is None else checked_run(runtime_run)
        self._native_limit = None if scope is None else scoped_native_limit(scope.runtime.config.profile)
        if scope is None and resource_gate is not None:
            raise ValueError("Exact generated native runtime and workload gate required.")
        self._resource_gate = None if scope is None else scope.require_workload_gate(resource_gate)
        self._leases = {}
        self._launching = set()
        self.generated = GeneratedManagedReviewDemo(**_DEV, **(
            {} if runtime_run is None else {"runtime_run": runtime_run}))
        self._runtime_run = self.generated.runtime_run
        self.controller = self.generated.controller
        self._sessions = {}
        self._windows = {}
        self.retained_directories = []
        self.retained_download_locators = []
        self._closed = False
        self._extraction = None
        self._extraction_controller = None

    @property
    def extraction_active(self):
        return self._extraction_controller is not None and self._extraction_controller.active

    @property
    def native_limit(self):
        return self._native_limit

    def _release_stopped_leases(self):
        # Release only after the launch has returned, no visible window
        # remains, and the exact session reports stopped native I/O.
        for key, stack in tuple(self._leases.items()):
            session = self._sessions.get(key)
            if key not in self._launching and key not in self._windows and (session is None or session.can_dispose):
                stack.close()
                del self._leases[key]

    def _session_changed(self):
        self._release_stopped_leases()
        self.changed.emit()

    @property
    def native_slots_used(self):
        self._release_stopped_leases()
        # Count pending launches, live writes and still-visible views once.
        # Pause, pending cancellation or review closure with live I/O do not
        # release a slot. Retained stopped evidence is not active work.
        keys = self._launching | self._windows.keys() | {
            key for key, session in self._sessions.items() if not session.can_dispose}
        return len(keys)

    @property
    def native_slot_available(self):
        return (not self._closed and not self.extraction_active
                and (self.native_limit is None or self.native_slots_used < self.native_limit))

    def _idle_extraction(self):
        if self._runtime_run is not None:
            self._runtime_run.checked_directory()
        if self.extraction_active:
            raise ValueError("Collect the active generated extraction before another review action.")

    @staticmethod
    def _key(item):
        flag = item.row.flag
        return flag.flag_id, flag.session_id

    def session_for(self, item):
        return self._sessions.get(self._key(item))

    def open_review(self, item):
        self._idle_extraction()
        self.generated.open_review(item)

    def prepare(self, item, candidate_id):
        self._idle_extraction()
        self.generated.prepare(item, candidate_id)

    def _new_session(self, item, *, unknown_total=False, visible_review=False):
        self._idle_extraction()
        if self._closed or QThread.currentThread() != self.thread():
            raise ValueError("Native launch requires the live Qt owner thread.")
        if type(unknown_total) is not bool or type(visible_review) is not bool:
            raise ValueError("Explicit generated length-reporting mode required.")
        if not self.native_slot_available:
            raise ValueError("Generated native profile capacity reached; close reviews and finish or cancel active requests.")
        page, request, inputs = self.generated.prepared_request_inputs(item)
        key = self._key(item)
        if key in self._sessions or key in self._launching:
            raise ValueError("Existing native request must be explicitly reconciled or discarded.")
        # Charge capacity before creating any profile, directory or response.
        self._launching.add(key)
        stack = ExitStack()
        try:
            if self._resource_gate is not None:
                stack.enter_context(self._resource_gate.hold("download", **_DEV, **_CONFIRM))
                self._leases[key] = stack
            session = FixtureQtDownload(self.controller, page, request, **inputs, hold_response=True,
                                       report_total=not unknown_total, visible_review=visible_review,
                                       recovery_queue=self.generated.queue, **_DEV, **(
                                           {} if self._runtime_run is None else {"runtime_run": self._runtime_run}))
            self._sessions[key] = session
            session.setParent(self)
            session.changed.connect(self._session_changed)
        except BaseException:
            self._launching.discard(key)
            self._release_stopped_leases()
            if key not in self._leases:
                stack.close()
            self.changed.emit()
            raise
        return session

    def start(self, item, *, unknown_total=False):
        session = self._new_session(item, unknown_total=unknown_total)
        try:
            session.start(**_CONFIRM)
        finally:
            self._launching.discard(self._key(item))
            self._session_changed()

    def open_visible_review(self, item, *, unknown_total=False):
        session = self._new_session(item, unknown_total=unknown_total, visible_review=True)
        key = self._key(item)
        try:
            window = GeneratedSourceReviewWindow(session, **_DEV)
            self._windows[key] = window
            window.closed.connect(lambda: self._window_closed(key))
            window.open(**_CONFIRM)
            return window
        finally:
            self._launching.discard(key)
            self._session_changed()

    def _window_closed(self, key):
        self._windows.pop(key, None)
        self._session_changed()

    def window_for(self, item):
        return self._windows.get(self._key(item))

    def _session(self, item):
        current = self.generated._current(item)
        session = self.session_for(current)
        if session is None:
            raise ValueError("Exact process-local native request required.")
        return session

    def _control_session(self, item):
        """Resolve only a still-live exact request, tolerating byte-progress refresh races.

        Controls operate on an already authorized native object, not a new
        durable decision. A progress callback (including another row's update)
        may change the displayed revision before a click is delivered. Never
        tolerate a different session, bound plan, stream, or terminal state.
        Other actions, including verification and queue admission, stay strict.
        """
        if type(item) is not ManagedReviewProgress:
            raise ValueError("Exact displayed native transfer required.")
        session = self.session_for(item)
        if session is None:
            raise ValueError("Exact process-local native request required.")
        session._owner()
        current = session._item()
        if not _same_live_transfer(item, current, session._request_handle):
            raise ValueError("Displayed native transfer changed; refresh and select again.")
        return session

    def release(self, item):
        self._idle_extraction()
        self._control_session(item).release_response(**_CONFIRM)

    def pause(self, item):
        self._idle_extraction()
        self._control_session(item).pause(**_CONFIRM)

    def resume(self, item):
        self._idle_extraction()
        self._control_session(item).resume(**_CONFIRM)

    def cancel(self, item):
        self._idle_extraction()
        self._control_session(item).cancel(**_CONFIRM)

    def close_review(self, item):
        self._idle_extraction()
        # Closing an already-open exact page neither authorizes a request nor
        # changes its progress. A native callback can advance before the queued
        # table refresh runs (particularly on Windows). Do not require the old
        # byte/progress snapshot to equal the newly recorded state for closure.
        # For every other action, the full displayed snapshot is still required.
        if type(item) is not ManagedReviewProgress:
            raise ValueError("Exact displayed generated review required.")
        session = self.session_for(item)
        if session is None:
            self.generated.close_review(item)
            return
        session._owner()
        flag = item.row.flag
        key = self._key(item)
        current = next((row for row in self.controller.capture().rows
                        if row.row.flag.flag_id == flag.flag_id), None)
        if (not item.can_close or item.callback is None
                or item.callback.request is not session._request_handle
                or item.row.store_id != session._handle.store_id
                or key != (session._handle.flag_id, session._handle.session_id)
                or current is None or not current.can_close
                or current.row.store_id != item.row.store_id
                or self._key(current) != key
                or current.row.flag.context != flag.context
                or current.row.search != item.row.search
                or current.callback is None
                or current.callback.request is not session._request_handle):
            raise ValueError("Exact still-open native review and original request required.")
        window = self.window_for(current)
        if window is not None:
            if window._session is not session or not window.close():
                raise ValueError("Visible review window refused exact closure.")
        else:
            # The native session rechecks the current durable page/session and
            # asks the bridge to close that exact registered page only.
            session.close_review(**_CONFIRM)

    def _dispose(self, session):
        session.changed.disconnect(self._session_changed)
        retained = session.dispose(**_CONFIRM)
        session.deleteLater()
        if retained is not None:
            self.retained_directories.append(retained)
        if session._download_ticket is not None:
            ticket = session._download_ticket
            self.retained_download_locators.append(json.dumps({"ticket": str(ticket.path), "sha256": ticket.sha256}))

    def discard(self, item):
        self._idle_extraction()
        item = self.generated._current(item)
        if self._key(item) in self._launching:
            raise ValueError("Wait for the native launch to return before discarding.")
        session = self.session_for(item)
        if session is not None and not session.can_dispose:
            raise ValueError("Native request may still be writing.")
        self.generated.discard(item)
        if session is not None:
            self._dispose(session)
            del self._sessions[self._key(item)]
            self._release_stopped_leases()

    def verify(self, item):
        self._idle_extraction()
        self._release_stopped_leases()
        with optional_workload_admission(None if self._runtime_run is None else self._runtime_run.runtime,
                                         self._resource_gate, "verification", **_DEV, **_CONFIRM):
            self._session(item).verify(**_CONFIRM)

    def prepare_queue(self, item):
        self._idle_extraction()
        self._session(item).recheck_completed_file()
        self.generated.prepare_queue(item)

    def enqueue(self, item):
        self._idle_extraction()
        self._session(item).recheck_completed_file()
        self.generated.enqueue(item)

    def extraction_handoff(self, item):
        self._idle_extraction()
        session = self._session(item)
        handoff = session.capture_extraction_handoff(self.generated.queue, **_CONFIRM)
        if self._extraction is None:
            self._extraction = NativeExtractionCoordinator(self.generated, **_DEV)
            self._extraction_controller = NativeExtractionController(self._extraction, **_DEV,
                resource_gate=self._resource_gate)
        return handoff

    def start_extraction(self, item, preview, *, confirmed=False):
        self._idle_extraction()
        if self.native_slots_used:
            raise ValueError("Close visible reviews and finish native browser requests before extracting.")
        handoff = self.extraction_handoff(item)
        self._extraction_controller.start(handoff, preview, confirmed=confirmed)

    @property
    def can_close(self):
        return (not self._closed and not self.native_slots_used
                and not self.extraction_active and (self._extraction is None or not self._extraction.busy))

    def close(self):
        if self._closed:
            return
        if not self.can_close:
            raise ValueError("Close visible reviews and cancel or finish active native fixtures and extraction before closing.")
        if self._runtime_run is not None:
            self._runtime_run.checked_directory()
        if not self.generated.demo.library_unchanged():
            raise RuntimeError("Generated source library changed unexpectedly.")
        if self._extraction is None:
            if not self.generated.unchanged():
                raise RuntimeError("Generated reservations changed unexpectedly.")
        else:
            # Even an uncertain two-store commit must remain available for
            # inspection; closing the generated UI never releases or deletes it.
            self.retained_directories.extend((self.generated.reservations.store.path.parent,
                                               self.generated.demo.journal.path.parent))
        if any(s._bound or s._download_ticket is not None for s in self._sessions.values()):
            for path in (self.generated.reservations.store.path.parent, self.generated.demo.journal.path.parent):
                if path not in self.retained_directories:
                    self.retained_directories.append(path)
        for session in self._sessions.values():
            self._dispose(session)
        self._sessions.clear()
        self._release_stopped_leases()
        self.generated.close()
        self._closed = True


def _label(text=""):
    label = QLabel(text)
    label.setWordWrap(True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


class NativeManagedReviewPanel(QWidget):
    """Explicit generated fixture controls and a native-evidence status table."""
    action_finished = Signal()
    selection_updated = Signal()

    def __init__(self, driver, *, development_mode=False, embedded=False):
        if (development_mode is not True or type(driver) is not NativeManagedReviewDemo
                or type(embedded) is not bool):
            raise PermissionError("Explicit generated native browser demonstration required.")
        super().__init__()
        self.driver = driver
        self._embedded = embedded
        self._rows = ()
        self._refresh_pending = False
        self._closing = False
        self._admission_review = None
        self._admission_ticket = None
        self._extraction_review = None
        self._settlement_review = None
        self._extraction_key = None
        self._active_extraction_title = None
        self._active_extraction_job = None
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, not embedded)
        self.setWindowTitle("Game Archive Manager — Native generated browser review")
        layout = QVBoxLayout(self)
        if not embedded:
            layout.addWidget(_label("Generated local fixture only. An isolated browser profile downloads generated bytes; no external websites or game files. Generated extraction only after separate review."))
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(("Game", "Review", "Native evidence", "Recorded status", "Browser-reported progress"))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.horizontalHeader().setStretchLastSection(True)
        if embedded:
            for column in (0, 2, 4):
                self.table.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
            for column in (1, 3):
                self.table.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        layout.addWidget(self.table)
        self.candidates = QComboBox()
        self.candidates.setPlaceholderText("Select a recorded eligible candidate")
        self.unknown_total = QCheckBox("Generated source omits Content-Length")
        layout.addWidget(self.candidates)
        layout.addWidget(self.unknown_total)
        self.feedback = _label()
        self.detail = _label()
        layout.addWidget(self.detail)
        self.native_capacity = _label()
        self.native_capacity.setVisible(driver.native_limit is not None)
        if driver.native_limit is not None:
            layout.addWidget(self.native_capacity)
        layout.addWidget(self.feedback)
        self.open_button = QPushButton("Open saved review")
        self.prepare_button = QPushButton("Prepare request")
        self.start_button = QPushButton("Direct fixture start")
        if embedded:
            self.start_button.hide()
        self.visible_button = QPushButton("Open visible browser review")
        self.discard_button = QPushButton("Discard preparation")
        self.close_button = QPushButton("Close review / decide later")
        self.release_button = QPushButton("Release generated response")
        self.pause_button = QPushButton("Pause download")
        self.resume_button = QPushButton("Resume download")
        self.cancel_button = QPushButton("Cancel download")
        self.verify_button = QPushButton("Verify native file")
        self.prepare_queue_button = QPushButton("Prepare extraction queue")
        self.enqueue_button = QPushButton("Confirm extraction enqueue")
        self.refresh_button = QPushButton("Refresh")
        self.copy_download_button = QPushButton("Copy download restart locator")
        self.copy_download_button.clicked.connect(self.copy_download_locator)
        self.copy_runtime_button = QPushButton("Copy independent runtime receipt", self)
        self.copy_runtime_button.clicked.connect(self.copy_runtime_receipt)
        self.copy_workload_button = QPushButton("Copy independent workload receipt", self)
        self.copy_workload_button.clicked.connect(self.copy_workload_receipt)
        self.runtime_receipt_saved = QCheckBox("I saved the original runtime receipt separately from the locators", self)
        self.runtime_receipt_saved.toggled.connect(self.update_actions)
        scoped = driver._runtime_run is not None
        bound = scoped and driver._runtime_run.workload_sha256 is not None
        self.copy_workload_button.setVisible(bound)
        self.copy_workload_button.setEnabled(bound)
        if bound:
            self.runtime_receipt_saved.setText("I saved BOTH original receipts separately from the locators")
        self.copy_runtime_button.setVisible(scoped)
        self.runtime_receipt_saved.setVisible(scoped)
        self.copy_runtime_button.setEnabled(scoped)
        self.runtime_receipt_saved.setEnabled(scoped)
        if scoped:
            receipt_row = QHBoxLayout()
            receipt_row.addWidget(self.copy_runtime_button)
            if bound:
                receipt_row.addWidget(self.copy_workload_button)
            receipt_row.addWidget(self.runtime_receipt_saved)
            layout.addLayout(receipt_row)
        for group in ((self.open_button, self.prepare_button, self.visible_button, self.start_button, self.discard_button, self.close_button),
                      (self.pause_button, self.resume_button, self.release_button, self.cancel_button),
                      (self.verify_button, self.prepare_queue_button, self.enqueue_button, self.refresh_button)):
            row = QHBoxLayout()
            for button in group:
                row.addWidget(button)
            layout.addLayout(row)
        layout.addWidget(self.copy_download_button)
        self.queue_feedback = _label()
        layout.addWidget(self.queue_feedback)
        self.admission_button = QPushButton("Review generated storage")
        self.reserve_button = QPushButton("Confirm generated reservation")
        self.extraction_button = QPushButton("Review generated extraction")
        self.run_extraction_button = QPushButton("Confirm generated extraction")
        self.inspect_button = QPushButton("Inspect generated output")
        storage_row = QHBoxLayout()
        for button in (self.admission_button, self.reserve_button, self.extraction_button,
                       self.run_extraction_button, self.inspect_button):
            storage_row.addWidget(button)
        layout.addLayout(storage_row)
        self.extraction_activity = _label("No active generated extraction.")
        self.extraction_progress = QProgressBar()
        self.extraction_progress.setRange(0, 1000)
        self.extraction_progress.setValue(0)
        self.extraction_progress.setFormat("No active extraction")
        self.cancel_extraction_button = QPushButton("Cancel active extraction")
        self.cancel_extraction_button.setEnabled(False)
        active_row = QHBoxLayout()
        active_row.addWidget(self.extraction_progress, 1)
        active_row.addWidget(self.cancel_extraction_button)
        layout.addWidget(self.extraction_activity)
        layout.addLayout(active_row)
        self._extraction_timer = QTimer(self)
        self._extraction_timer.setInterval(50)
        self._extraction_timer.timeout.connect(self.poll_extraction)
        self.cancel_extraction_button.clicked.connect(self.request_extraction_cancel)
        settlement_row = QHBoxLayout()
        self.settlement_button = QPushButton("Review stopped job settlement")
        self.stopped_writes = QCheckBox("I confirm writes have stopped")
        self.settle_button = QPushButton("Confirm settlement")
        for button in (self.settlement_button, self.stopped_writes, self.settle_button):
            settlement_row.addWidget(button)
        layout.addLayout(settlement_row)
        recovery_row = QHBoxLayout()
        self.copy_recovery_button = QPushButton("Prepare and copy restart locator")
        self.copy_recovery_button.setEnabled(False)
        self.copy_recovery_button.clicked.connect(lambda: self.perform_extraction(self.copy_recovery))
        self.locator_saved = QCheckBox("I saved the exact locator separately")
        self.locator_saved.setEnabled(False)
        self.locator_saved.toggled.connect(self.update_actions)
        recovery_row.addWidget(self.copy_recovery_button)
        recovery_row.addWidget(self.locator_saved)
        recovery_row.addStretch()
        layout.addLayout(recovery_row)
        self.extraction_feedback = _label("Review a verified queued job to reserve logical fixture storage. No actual drive is probed.")
        layout.addWidget(self.extraction_feedback)
        for button, action in ((self.admission_button, self.review_admission),
                               (self.reserve_button, self.confirm_admission),
                               (self.extraction_button, self.review_extraction),
                               (self.run_extraction_button, self.confirm_extraction),
                               (self.inspect_button, self.inspect_extraction),
                               (self.settlement_button, self.review_settlement),
                               (self.settle_button, self.confirm_settlement)):
            button.clicked.connect(lambda checked=False, operation=action: self.perform_extraction(operation))
        self.open_button.clicked.connect(lambda: self.perform(driver.open_review))
        self.prepare_button.clicked.connect(lambda: self.perform(
            lambda item: driver.prepare(item, self.candidates.currentData())))
        self.start_button.clicked.connect(lambda: self.perform(
            lambda item: self.begin_native(item, visible=False)))
        self.visible_button.clicked.connect(lambda: self.perform(
            lambda item: self.begin_native(item, visible=True)))
        for button, action in ((self.discard_button, driver.discard), (self.close_button, driver.close_review),
                               (self.pause_button, driver.pause), (self.resume_button, driver.resume),
                               (self.release_button, driver.release), (self.cancel_button, driver.cancel),
                               (self.verify_button, driver.verify), (self.prepare_queue_button, driver.prepare_queue),
                               (self.enqueue_button, driver.enqueue)):
            button.clicked.connect(lambda checked=False, operation=action: self.perform(operation))
        self.refresh_button.clicked.connect(self.refresh)
        self.table.currentCellChanged.connect(self.select)
        self.candidates.currentIndexChanged.connect(self.update_actions)
        self.stopped_writes.toggled.connect(self.update_actions)
        driver.changed.connect(self.schedule_refresh)
        self.refresh()

    def enable_compact_actions(self, toolbar=None):
        """Use one compact manual menu; primary workflow is the batch owner."""
        from .workspace_tabs import ControlMenu
        groups = [
            (self.open_button, self.prepare_button, self.visible_button, self.discard_button,
             self.close_button),
            (self.pause_button, self.resume_button, self.release_button, self.cancel_button,
             self.verify_button, self.prepare_queue_button, self.enqueue_button),
            (self.admission_button, self.reserve_button, self.extraction_button,
             self.run_extraction_button, self.inspect_button, self.settlement_button, self.settle_button),
            (self.copy_download_button, self.copy_recovery_button, self.refresh_button),
        ]
        if self.driver._runtime_run is not None:
            receipts = [self.copy_runtime_button]
            if self.driver._runtime_run.workload_sha256 is not None:
                receipts.append(self.copy_workload_button)
            groups.append(tuple(receipts))
        self.manual_menu = ControlMenu("☰  Manual / Diagnostics", groups, self)
        self.manual_toggle = QCheckBox("Show manual review fields")
        self.manual_toggle.toggled.connect(self.set_manual_details)
        menu_row = QHBoxLayout() if toolbar is None else toolbar
        menu_row.addWidget(self.manual_menu)
        menu_row.addWidget(self.manual_toggle)
        menu_row.addStretch(1)
        if toolbar is None:
            self.layout().insertLayout(0, menu_row)
        self.set_manual_details(False)

    def set_manual_details(self, visible):
        if self.manual_toggle.isChecked() != visible:
            self.manual_toggle.blockSignals(True)
            self.manual_toggle.setChecked(visible)
            self.manual_toggle.blockSignals(False)
        for widget in (self.candidates, self.unknown_total, self.detail, self.queue_feedback,
                       self.stopped_writes, self.locator_saved, self.extraction_feedback,
                       self.cancel_extraction_button):
            widget.setVisible(visible)
        self.runtime_receipt_saved.setVisible(visible and self.driver._runtime_run is not None)

    def selected(self):
        index = self.table.currentRow()
        cell = self.table.currentItem()
        return (self._rows[index] if cell is not None and cell.isSelected()
                and not self.table.isRowHidden(index) and 0 <= index < len(self._rows) else None)

    def select_flag(self, flag_id):
        """Navigate to the exact saved decision; no opening or transfer action."""
        self.refresh()
        matches = [index for index, row in enumerate(self._rows)
                   if row.row.flag.flag_id == flag_id]
        if len(matches) != 1:
            self.table.clearSelection()
            self.table.setCurrentCell(-1, -1)
            self.select()
            return False
        self.table.setCurrentCell(matches[0], 0)
        self.table.selectRow(matches[0])
        return True

    def schedule_refresh(self):
        if not self._refresh_pending and not self._closing:
            self._refresh_pending = True
            QTimer.singleShot(0, self.refresh)

    def refresh(self):
        self._refresh_pending = False
        if self._closing:
            return
        # Journals are owned by the background generated worker until its
        # result is collected. Do not wait on their locks on the GUI thread.
        if self.driver.extraction_active:
            self.update_actions()
            return
        current = self.selected()
        chosen_candidate = self.candidates.currentData()
        flag_id = None if current is None else current.row.flag.flag_id
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        try:
            self._rows = self.driver.controller.capture().rows
            queue = self.driver.generated.queue_view().rows(kind="extract")
        except _ERRORS as exc:
            self._rows = ()
            self.feedback.setText(f"Evidence unavailable; refresh explicitly. {exc}")
            self.queue_feedback.setText("Queue evidence unavailable.")
        else:
            self.table.setRowCount(len(self._rows))
            for index, item in enumerate(self._rows):
                flag = item.row.flag
                session = self.driver.session_for(item)
                native = None if session is None else session.status
                phase = "No local native request" if native is None else _PHASE[native.phase]
                if native is not None and native.phase == "active":
                    if native.cancelling:
                        phase = "Cancelling…"
                    elif native.pause_pending is not None:
                        phase = "Pausing…" if native.pause_pending else "Resuming…"
                    elif native.paused:
                        phase = "Download paused"
                if item.reconciliation_required:
                    phase = "Reconciliation required"
                values = (item.row.search.target.title, "Open" if flag.session_open else "Closed",
                          phase, flag.status.replace("_", " ").capitalize())
                for column, value in enumerate(values):
                    self.table.setItem(index, column, QTableWidgetItem(value))
                # A durable journal receipt is not evidence of a live Qt request.
                if (native is not None and not item.reconciliation_required
                        and native.phase in ("active", "completed")):
                    bar = QProgressBar()
                    if native.reported_total_bytes is None:
                        if native.paused:
                            self.table.setItem(index, 4, QTableWidgetItem(f"Paused · {native.received_bytes:,} bytes"))
                            bar = None
                        elif native.phase == "active":
                            bar.setRange(0, 0)
                            bar.setTextVisible(False)
                        else:
                            self.table.setItem(index, 4, QTableWidgetItem("Total unknown"))
                            bar = None
                    else:
                        bar.setRange(0, 1000)
                        value = 100 * native.received_bytes / native.reported_total_bytes
                        bar.setValue(round(value * 10))
                        bar.setFormat(("Paused · " if native.paused else "") + f"{value:.1f}%")
                    if bar is not None:
                        self.table.setCellWidget(index, 4, bar)
                else:
                    self.table.setItem(index, 4, QTableWidgetItem("Not live / unknown"))
                if flag.flag_id == flag_id:
                    self.table.setCurrentCell(index, 0)
            if not self._embedded:
                self.table.resizeColumnsToContents()
            self.queue_feedback.setText(f"Generated extraction queue: {len(queue)} recorded job(s). "
                                        "Logical fixture claims and extraction require separate confirmation.")
        self.table.blockSignals(False)
        self.select()
        refreshed = self.selected()
        # Preserve the user's still-eligible candidate selection across progress
        # refreshes, but never reuse a selection for a changed session/search.
        if (current is not None and refreshed is not None and refreshed.can_prepare
                and refreshed.row.flag.flag_id == current.row.flag.flag_id
                and refreshed.row.flag.session_id == current.row.flag.session_id
                and refreshed.row.search == current.row.search and chosen_candidate is not None):
            index = self.candidates.findData(chosen_candidate)
            if index >= 0:
                self.candidates.setCurrentIndex(index)

    def select(self, *_):
        item = self.selected()
        self.candidates.blockSignals(True)
        self.candidates.clear()
        if item is not None and item.can_prepare:
            for decision in item.row.search.selection.decisions:
                if decision.status == "eligible":
                    candidate = decision.candidate
                    self.candidates.addItem(f"{candidate.title} — {candidate.candidate_id}", candidate.candidate_id)
        self.candidates.setCurrentIndex(-1)
        self.candidates.blockSignals(False)
        self.update_actions()

    def update_actions(self, *_):
        limit = self.driver.native_limit
        if limit is not None:
            if self.driver.extraction_active:
                self.native_capacity.setText("Generated extraction active; native reviews and transfers must wait.")
            else:
                used = self.driver.native_slots_used
                self.native_capacity.setText(f"Native review/transfer slots: {used}/{limit}."
                    + (" Close a review or wait for an active request to stop." if used >= limit else ""))
        if self.driver.extraction_active:
            for control in (self.open_button, self.prepare_button, self.start_button,
                            self.visible_button, self.unknown_total, self.close_button,
                            self.discard_button, self.release_button, self.cancel_button,
                            self.pause_button, self.resume_button,
                            self.verify_button, self.prepare_queue_button, self.enqueue_button,
                            self.admission_button, self.reserve_button, self.extraction_button,
                            self.run_extraction_button, self.inspect_button, self.settlement_button,
                            self.stopped_writes, self.settle_button, self.refresh_button, self.copy_recovery_button,
                            self.locator_saved, self.copy_download_button,
                            self.copy_runtime_button, self.copy_workload_button, self.runtime_receipt_saved):
                control.setEnabled(False)
            self.candidates.setEnabled(False)
            activity = self.driver._extraction_controller.activity
            self.cancel_extraction_button.setEnabled(not activity.cancel_requested)
            self.selection_updated.emit()
            return
        self.refresh_button.setEnabled(True)
        self.copy_runtime_button.setEnabled(self.driver._runtime_run is not None)
        self.copy_workload_button.setEnabled(self.driver._runtime_run is not None
                                            and self.driver._runtime_run.workload_sha256 is not None)
        self.runtime_receipt_saved.setEnabled(self.driver._runtime_run is not None)
        self.candidates.setEnabled(True)
        self.cancel_extraction_button.setEnabled(False)
        item = self.selected()
        flag = None if item is None else item.row.flag
        session = None if item is None else self.driver.session_for(item)
        native = None if session is None else session.status
        phase = None if native is None else native.phase
        self.copy_download_button.setEnabled(session is not None and session._download_ticket is not None)
        self.open_button.setEnabled(item is not None and (item.row.can_open or
            flag.status == "review_open" and flag.session_open and not item.page_registered and flag.transfer is None))
        self.prepare_button.setEnabled(item is not None and item.can_prepare and self.candidates.currentIndex() >= 0)
        can_start = (item is not None and item.can_start and native is None
                     and self._runtime_receipt_attested() and self.driver.native_slot_available)
        self.start_button.setEnabled(can_start and not self._embedded)
        self.visible_button.setEnabled(can_start)
        self.unknown_total.setEnabled(can_start)
        self.close_button.setEnabled(item is not None and item.can_close)
        self.discard_button.setEnabled(item is not None and item.callback is not None
            and item.callback.phase in ("prepared", "start_uncertain") and flag.transfer is None and flag.session_open
            and (session is None or session.can_dispose))
        live = phase == "active" and not native.cancelling
        controllable = live and not item.reconciliation_required and native.pause_pending is None
        self.pause_button.setEnabled(controllable and not native.paused)
        self.resume_button.setEnabled(controllable and native.paused)
        self.release_button.setEnabled(controllable and not native.paused)
        self.cancel_button.setEnabled(live)
        ready = (item is not None and not item.reconciliation_required and phase == "completed")
        self.verify_button.setEnabled(ready and flag.status == "verification_pending")
        self.prepare_queue_button.setEnabled(ready and flag.status == "extraction_intent_ready")
        self.enqueue_button.setEnabled(ready and flag.status == "extraction_queue_prepared")
        coordinator = self.driver._extraction
        handoff = None if session is None else session._extraction_handoff
        job_id = None if handoff is None else handoff.demand.job_id
        selected_key = None if item is None else self.driver._key(item)
        if self._extraction_key != selected_key:
            self._admission_review = self._extraction_review = None
            self._admission_ticket = None
            self._settlement_review = None
            self._extraction_key = selected_key
            self.locator_saved.setChecked(False)
            self.stopped_writes.setChecked(False)
            self.extraction_feedback.setText("Select a verified queued job. All capacity is logical fixture capacity.")
        available = coordinator is None or (not coordinator.busy and not coordinator._uncertain)
        queued = ready and flag.status == "extraction_queued"
        admitted = coordinator is not None and coordinator._admitted.get(job_id) is handoff and handoff is not None
        finished = coordinator is not None and job_id in coordinator._results
        reviewing_admission = (available and queued and not admitted and self._admission_review is not None
                               and self._admission_review.handoff is handoff)
        recovery_prepared = (reviewing_admission and coordinator is not None
                             and coordinator.admission_recovery_prepared(self._admission_review, self._admission_ticket))
        self.admission_button.setEnabled(available and queued and not admitted)
        self.locator_saved.setEnabled(recovery_prepared)
        self.reserve_button.setEnabled(recovery_prepared and self.locator_saved.isChecked()
                                       and self._runtime_receipt_attested())
        self.extraction_button.setEnabled(available and admitted and not finished)
        self.run_extraction_button.setEnabled(available and admitted and not finished and self._extraction_review is not None)
        recovery_available = coordinator is not None and coordinator.can_inspect_uncertain(handoff)
        self.inspect_button.setText("Inspect reconciliation evidence" if recovery_available else "Inspect generated output")
        self.inspect_button.setEnabled((available and admitted and finished) or recovery_available)
        self.copy_recovery_button.setText("Prepare and copy restart locator" if reviewing_admission and not recovery_prepared
                                          else "Copy restart evidence locator")
        self.copy_recovery_button.setEnabled(reviewing_admission or (coordinator is not None and handoff is not None
                                             and coordinator.recovery_ticket(handoff) is not None))
        settleable = available and coordinator is not None and coordinator.can_review_settlement(handoff)
        self.settlement_button.setEnabled(settleable)
        self.stopped_writes.setEnabled(settleable and self._settlement_review is not None)
        self.settle_button.setEnabled(settleable and self._settlement_review is not None
                                     and self.stopped_writes.isChecked())
        self.detail.setText("" if native is None else native.message)
        self.selection_updated.emit()

    def review_admission(self, item):
        self._admission_review = self._admission_ticket = None
        self.locator_saved.setChecked(False)
        handoff = self.driver.extraction_handoff(item)
        review = self.driver._extraction.preview_admission(handoff)
        self._admission_review = review
        demand = handoff.demand
        return (f"Generated logical storage review: {demand.output.bytes_required} output bytes + "
                f"{demand.scratch.bytes_required} scratch bytes; zero new input bytes. "
                "Prepare and copy the restart locator, save it separately, then attest the save before "
                "confirming the claim. No disk space allocated.")

    def confirm_admission(self, item):
        if not self._runtime_receipt_attested():
            raise PermissionError("Save the independent original runtime receipt before confirming storage.")
        review, ticket = self._admission_review, self._admission_ticket
        saved = self.locator_saved.isChecked()
        self._admission_review = self._admission_ticket = None
        self.locator_saved.setChecked(False)
        handoff = self.driver.extraction_handoff(item)
        if review is None or review.handoff is not handoff:
            raise ValueError("Review storage for this exact native source first.")
        result = self.driver._extraction.confirm_admission(review, confirmed=True, capacity_authorized=True,
                                                            recovery_ticket=ticket, locator_saved=saved)
        if not result.decision.admitted:
            return f"Logical capacity deferred: {result.decision.status}. No claim recorded."
        return "Generated claim recorded and exact job bound. Extraction has not started."

    def review_extraction(self, item):
        self._extraction_review = None
        handoff = self.driver.extraction_handoff(item)
        plan = self.driver._extraction.preview_extraction(handoff)
        self._extraction_review = plan
        names = ", ".join(member.name for member in plan.archive.members)
        return (f"Review extraction of {plan.archive.expanded_bytes} bytes: {names}. "
                "Confirm separately to publish only these generated members. The source and claim will be retained.")

    def confirm_extraction(self, item):
        plan = self._extraction_review
        self._extraction_review = None
        title = item.row.search.target.title
        try:
            self.driver.start_extraction(item, plan, confirmed=True)
        finally:
            # Even if thread startup reports a failure after the worker
            # claimed its token, the owner must still collect that worker.
            if self.driver.extraction_active:
                self._active_extraction_title = title
                self._active_extraction_job = self.driver._extraction_controller.activity.job_id
                self.extraction_progress.setRange(0, 0)
                self.extraction_activity.setText(f"Starting generated extraction: {title}.")
                self._extraction_timer.start()
        return f"Generated extraction requested for {title}. Wait for its recorded outcome before settlement."

    def request_extraction_cancel(self):
        controller = self.driver._extraction_controller
        if controller is None or not self.driver.extraction_active:
            return
        try:
            controller.request_cancel(self._active_extraction_job, confirmed=True)
        except _ERRORS as exc:
            self.extraction_activity.setText(f"Cancellation request refused: {exc}")
            return
        self.cancel_extraction_button.setEnabled(False)
        self.extraction_activity.setText(
            f"Cancellation requested for {self._active_extraction_title}; waiting for a safe boundary and recorded outcome.")

    def poll_extraction(self):
        controller = self.driver._extraction_controller
        if controller is None or not controller.active:
            self._extraction_timer.stop()
            return
        activity = controller.activity
        title = self._active_extraction_title
        progress = activity.progress
        if progress is not None:
            self.extraction_progress.setRange(0, 1000)
            value = (round(1000 * progress.bytes_completed / progress.bytes_total)
                     if progress.bytes_total else 0)
            self.extraction_progress.setValue(value)
            self.extraction_progress.setFormat(
                f"{progress.members_completed}/{progress.members_total} members · "
                f"{progress.bytes_completed}/{progress.bytes_total} bytes")
        self.extraction_activity.setText(
            f"{title}: cancellation requested; waiting for recorded outcome." if activity.cancel_requested
            else f"{title}: generated extraction active; progress is not completion.")
        completion = controller.poll()
        if completion is None:
            self.cancel_extraction_button.setEnabled(not activity.cancel_requested)
            return
        self._extraction_timer.stop()
        self._active_extraction_title = self._active_extraction_job = None
        self.cancel_extraction_button.setEnabled(False)
        self.extraction_progress.setRange(0, 1000)
        self.refresh()
        if completion.error is not None:
            self.extraction_progress.setValue(0)
            self.extraction_progress.setFormat("Extraction not confirmed")
            message = f"Generated extraction action refused for {title}: {completion.error}"
            if self.driver._extraction._uncertain:
                message += " Reconciliation required; generated journals and any claim are retained."
        else:
            result = completion.result
            if result.outcome == "completed":
                self.extraction_progress.setValue(1000)
            self.extraction_progress.setFormat(result.outcome.capitalize())
            message = (f"Generated extraction recorded: {result.outcome}; {result.members_completed} member(s), "
                       f"{result.bytes_completed} bytes ({title}). Source and storage claim retained. Inspect output separately.")
            if completion.cancel_requested and result.outcome != "cancelled":
                message += " Cancellation was requested, but the recorded outcome takes precedence."
        self.extraction_activity.setText(message)
        self.extraction_feedback.setText(message)
        self.action_finished.emit()

    def _runtime_receipt_attested(self):
        return self.driver._runtime_run is None or self.runtime_receipt_saved.isChecked()

    def begin_native(self, item, *, visible):
        if not self._runtime_receipt_attested():
            raise PermissionError("Save the independent original runtime receipt before starting a native review.")
        action = self.driver.open_visible_review if visible else self.driver.start
        return action(item, unknown_total=self.unknown_total.isChecked())

    def copy_runtime_receipt(self):
        run = self.driver._runtime_run
        if run is None or self.driver.extraction_active or not self.copy_runtime_button.isEnabled():
            return False
        try:
            receipt = run.receipt()
        except _ERRORS as exc:
            self.runtime_receipt_saved.setChecked(False)
            self.feedback.setText(f"Runtime receipt unavailable: {exc}")
            return False
        QApplication.clipboard().setText(receipt)
        self.feedback.setText("Original runtime receipt copied. Save it independently of all restart locators, "
                              "then attest the save. Paste it into the separate receipt field for scoped recovery.")
        return True

    def copy_workload_receipt(self):
        run = self.driver._runtime_run
        if (run is None or run.workload_sha256 is None or self.driver.extraction_active
                or not self.copy_workload_button.isEnabled()):
            return False
        try:
            receipt = run.require_workload_gate(self.driver._resource_gate).receipt()
        except _ERRORS as exc:
            self.runtime_receipt_saved.setChecked(False)
            self.feedback.setText(f"Workload receipt unavailable: {exc}")
            return False
        QApplication.clipboard().setText(receipt)
        self.feedback.setText("Original workload receipt copied. Save it separately from the runtime receipt and restart locators.")
        return True

    def copy_download_locator(self):
        if self.driver.extraction_active:
            return False
        item = self.selected()
        session = None if item is None else self.driver.session_for(item)
        ticket = None if session is None else session._download_ticket
        if ticket is None or not self.copy_download_button.isEnabled():
            return False
        QApplication.clipboard().setText(json.dumps({"ticket": str(ticket.path), "sha256": ticket.sha256}))
        suffix = (" Supply the independently saved runtime receipt in its separate field."
                  if self.driver._runtime_run is not None else "")
        self.feedback.setText("Download restart locator copied. Save it separately; paste into Restart inspection "
                              "to read recorded download evidence. No resume, verification or extraction authority."
                              + suffix)
        return True

    def copy_recovery(self, item):
        handoff = self.driver._session(item)._extraction_handoff
        coordinator = self.driver._extraction
        review = self._admission_review
        if review is not None and review.handoff is handoff:
            self._admission_ticket = None
            self.locator_saved.setChecked(False)
            ticket = coordinator.prepare_admission_recovery(review, confirmed=True)
            QApplication.clipboard().setText(json.dumps({"ticket": str(ticket.path), "sha256": ticket.sha256}))
            self._admission_ticket = ticket
            suffix = (" Keep the independent runtime receipt separately saved as well."
                      if self.driver._runtime_run is not None else "")
            return ("Prepared generated restart locator copied without recording a claim. Save the exact path "
                    "and SHA-256 separately (not just on the clipboard), then attest the save before confirming."
                    + suffix)
        ticket = coordinator.recovery_ticket(handoff)
        if ticket is None:
            raise ValueError("No generated restart evidence locator recorded.")
        QApplication.clipboard().setText(json.dumps({"ticket": str(ticket.path), "sha256": ticket.sha256}))
        return ("Generated restart evidence locator copied. Save the exact path and SHA-256 separately "
                "before closing. Inspection only; no restart, release or settlement authority.")

    def inspect_extraction(self, item):
        # The original already-issued handle can independently report changed
        # bytes; do not require a new native verification before inspection.
        handoff = self.driver._session(item)._extraction_handoff
        coordinator = self.driver._extraction
        if coordinator.can_inspect_uncertain(handoff):
            evidence = coordinator.inspect_uncertain(handoff)
            job = evidence.job
            state = job.state + (f" ({job.outcome})" if job.outcome else "")
            output = ("no recorded attempt to inspect" if evidence.inspection is None
                      else evidence.inspection.status)
            detail = ("" if evidence.inspection is None or evidence.inspection.reason is None
                      else f" ({evidence.inspection.reason})")
            return (f"Reconciliation required. Recorded job: {state}; logical claim: {evidence.claim_status}; "
                    f"output evidence: {output}{detail}. Job/ledger revisions: "
                    f"{evidence.job_revision}/{evidence.reservation_revision}. "
                    "Read-only historical evidence; no claim release, settlement, restart or file removal authorized.")
        result = coordinator.inspect(handoff)
        return f"Generated output inspection: {result.status}. Inspection does not release storage or remove files."

    def review_settlement(self, item):
        self._settlement_review = None
        self.stopped_writes.setChecked(False)
        handoff = self.driver._session(item)._extraction_handoff
        review = self.driver._extraction.preview_settlement(handoff)
        self._settlement_review = review
        action = ("Release the exact logical storage claim and acknowledge the recorded outcome"
                  if review.release_pending else "Acknowledge the already recorded logical claim release")
        claimed_bytes = sum(byte_count for _, byte_count in review.reservation.demand.totals)
        outcome = review.job.outcome
        evidence = (f"Verified {review.inspection.member_count} generated member(s), "
                    f"{review.inspection.byte_count} output bytes." if outcome == "completed"
                    else f"Recorded {outcome} extraction. No output is certified complete; any partial evidence is retained.")
        return (f"{evidence} Reviewed logical claim: {claimed_bytes} bytes. "
                f"{action} only after confirming writes have stopped. "
                "The source and extracted output will not be deleted.")

    def confirm_settlement(self, item):
        review = self._settlement_review
        attested = self.stopped_writes.isChecked()
        self._settlement_review = None
        self.stopped_writes.setChecked(False)
        handoff = self.driver._session(item)._extraction_handoff
        if review is None or review.handoff is not handoff:
            raise ValueError("Review settlement for this exact generated job first.")
        self.driver._extraction.confirm_settlement(review, writes_stopped=attested, confirmed=True)
        if review.job.outcome == "completed":
            return "Generated job finished. Logical claim released and acknowledged; source and output retained."
        return (f"Generated job settled as {review.job.outcome}, not completed. "
                "Logical claim released and acknowledged; source and any partial output retained.")

    def perform_extraction(self, action):
        if self.driver.extraction_active:
            return
        item = self.selected()
        if item is None:
            return
        try:
            message = action(item)
        except _ERRORS as exc:
            message = f"Generated extraction action refused: {exc}"
            coordinator = self.driver._extraction
            if coordinator is not None and coordinator._uncertain:
                message += " Reconciliation required; generated journals and any claim are retained."
        self.extraction_feedback.setText(message)
        self.refresh()
        self.action_finished.emit()

    def perform(self, action):
        if self.driver.extraction_active:
            return
        item = self.selected()
        if item is None:
            return
        try:
            action(item)
        except _ERRORS as exc:
            self.feedback.setText(f"Action refused: {exc}")
        else:
            self.feedback.setText("Generated action requested or recorded. Inspect the native and journal evidence.")
        self.refresh()
        self.action_finished.emit()

    def closeEvent(self, event):
        try:
            self.driver.close()
        except _ERRORS as exc:
            self.feedback.setText(f"Demo remains open: {exc}")
            event.ignore()
        else:
            self._closing = True
            self.driver.changed.disconnect(self.schedule_refresh)
            event.accept()


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--development-mode", action="store_true", required=True)
    args = parser.parse_args(argv)
    app = QApplication([])
    driver = NativeManagedReviewDemo(development_mode=args.development_mode)
    panel = NativeManagedReviewPanel(driver, **_DEV)
    panel.resize(1250, 480)
    panel.show()
    result = app.exec()
    if not driver._closed:
        driver.close()
    for locator in driver.retained_download_locators:
        print("Retained download locator:", locator, flush=True)
    for path in driver.retained_directories:
        print(f"Retained generated evidence: {path}")
    driver.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
