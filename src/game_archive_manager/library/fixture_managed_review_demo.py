"""Interactive generated manual-review and progress demo; no real download.

Launch:
    python -m game_archive_manager.library.fixture_managed_review_demo --development-mode
"""
from hashlib import sha256
from io import BytesIO
import sqlite3
from uuid import uuid4
import zipfile

from ..core.runtime_run import checked_run
from .generated_capacity import generated_storage, _STAGE, _DEST
from .fixture_acquisition_plan import GeneratedSourceArtifact
from .fixture_browser_bridge import FixtureBrowserCallback
from .fixture_managed_review import FixtureManagedReview
from .manual_decision_demo import create_demo
from .pending_download_review import read_pending_snapshot
from .persistent_storage_reservations import PersistentStorageReservations
from .persistent_job_journal import PersistentJobJournal
from .queue_dashboard import capture_queue_dashboard
from .source_adapter import review_fixture_source

_DEV = {"development_mode": True}
_CONFIRM = {"confirmed": True}
_ERRORS = (ValueError, PermissionError, RuntimeError, OSError, sqlite3.Error)


class GeneratedManagedReviewDemo:
    """Disposable scenario driver. It never executes browser or queue work."""
    def __init__(self, *, runtime_run=None, development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit development-only managed review demo required.")
        self.runtime_run = None if runtime_run is None else checked_run(runtime_run)
        self.demo = create_demo(**_DEV, **(
            {} if runtime_run is None else {"runtime_run": self.runtime_run}))
        self.controller = FixtureManagedReview(self.demo.journal, **_DEV)
        self.pending = read_pending_snapshot(self.demo.library_path, platform="PS2", **_DEV)
        self.reservations = PersistentStorageReservations.create(self.demo.library_path.parent,
            "generated-managed-review-demo", safety_floor_bytes=1, **_DEV)
        self._reservation_bytes = self.reservations.store.path.read_bytes()
        self.queue = PersistentJobJournal.create(self.reservations, **_DEV)
        self.volumes, self.evidence = generated_storage()
        archive = BytesIO()
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("generated.iso", b"generated demonstration bytes")
        self.payload = archive.getvalue()
        self._pages = {}
        self._requests = {}

    def _current(self, item):
        if self.runtime_run is not None:
            self.runtime_run.checked_directory()
        current = next((r for r in self.controller.capture().rows
                        if r.row.flag.flag_id == item.row.flag.flag_id), None)
        if current != item:
            raise ValueError("Displayed review changed; refresh and select again.")
        return current

    @staticmethod
    def _key(item):
        flag = item.row.flag
        return flag.flag_id, flag.session_id

    def open_review(self, item):
        item = self._current(item)
        row = item.row
        if row.can_open:
            page = self.controller.open_review(row, **_CONFIRM)
        else:
            page = self.controller.attach_open_review(row, **_CONFIRM)
        self._pages[(page.flag_id, page.session_id)] = page

    def prepare(self, item, candidate_id):
        item = self._current(item)
        if not item.can_prepare:
            raise ValueError("Current unbound generated review required.")
        key = self._key(item)
        choice = self.controller.choose_candidate(item.row, candidate_id)
        catalog = self.demo.source
        artifact = GeneratedSourceArtifact(catalog.source_id, catalog.revision, candidate_id, self.payload)
        plan = self.controller.plan_choice(choice, self.pending, catalog, artifact, str(uuid4()),
                                           staging_volume_id=_STAGE, destination_volume_id=_DEST)
        inputs = dict(pending=self.pending, catalog=catalog, artifact=artifact, reservations=self.reservations,
                      volumes=self.volumes, evidence=self.evidence)
        page = self._pages[key]
        request = self.controller.prepare_request(page, plan, **inputs, **_CONFIRM)
        self._requests[key] = request, inputs

    def prepared_request_inputs(self, item):
        """Expose exact current generated handles and a fresh copy of start inputs."""
        item = self._current(item)
        if not item.can_start:
            raise ValueError("Current prepared generated request required.")
        key = self._key(item)
        request, inputs = self._requests[key]
        return self._pages[key], request, dict(inputs)

    def start(self, item):
        page, request, inputs = self.prepared_request_inputs(item)
        self.controller.start_request(page, request, **inputs, **_CONFIRM)

    def discard(self, item):
        item = self._current(item)
        key = self._key(item)
        request, _ = self._requests[key]
        self.controller.discard_prepared(self._pages[key], request, **_CONFIRM)
        del self._requests[key]

    def close_review(self, item):
        item = self._current(item)
        if not item.can_close:
            raise ValueError("Current open generated page required.")
        key = self._key(item)
        changed = self.controller.close_page(self._pages[key], **_CONFIRM)
        if changed.flag.transfer is None:
            self._requests.pop(key, None)

    def signal(self, item, action):
        item = self._current(item)
        if item.kind != "started":
            raise ValueError("Current active generated request required.")
        key = self._key(item)
        request, _ = self._requests[key]
        view = item.callback
        sequence = view.last_sequence + 1
        if action == "progress":
            received = min(request.expected_bytes, view.recorded_bytes + max(1, request.expected_bytes // 4))
            # Simulate a first report with unknown total, then a known report.
            total = None if sequence == 1 else request.expected_bytes
            callback = FixtureBrowserCallback(sequence, "progress", received, total)
        elif action == "complete":
            callback = FixtureBrowserCallback(sequence, "complete", request.expected_bytes, request.expected_bytes)
        elif action in ("cancel", "fail"):
            callback = FixtureBrowserCallback(sequence, action)
        else:
            raise ValueError("Unknown generated callback.")
        self.controller.deliver(self._pages[key], request, callback)

    def verify(self, item):
        item = self._current(item)
        key = self._key(item)
        _, inputs = self._requests[key]
        selection = item.row.search.selection
        reviewed = review_fixture_source(self.pending, selection.request, selection.policy,
                                         self.demo.source, **_DEV)
        self.controller.verify_completion(item, reviewed, self.pending, self.demo.source,
            inputs["artifact"], expected_sha256=sha256(self.payload).hexdigest(),
            writes_stopped=True, **_CONFIRM)

    def prepare_queue(self, item):
        self.controller.prepare_queue(self._current(item), self.queue, **_CONFIRM)

    def enqueue(self, item):
        self.controller.reconcile_queue(self._current(item), self.queue, **_CONFIRM)

    def queue_view(self):
        return capture_queue_dashboard(self.queue, **_DEV)

    def unchanged(self):
        return (self.demo.library_unchanged()
                and self.reservations.store.path.read_bytes() == self._reservation_bytes)

    def close(self):
        self.queue.close()
        self.reservations.close()


def create_panel(driver, *, development_mode=False):
    """Build a separate development-only demo; existing app wiring is unchanged."""
    if development_mode is not True or type(driver) is not GeneratedManagedReviewDemo:
        raise PermissionError("Explicit generated managed review demonstration required.")
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import (QComboBox, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget)
    from .fixture_managed_progress_panel import FixtureManagedProgressPanel

    class ManagedReviewDemoPanel(QWidget):
        def __init__(self):
            super().__init__()
            self.setWindowTitle("Game Archive Manager — generated manual review demo")
            layout = QVBoxLayout(self)
            self.progress = FixtureManagedProgressPanel(driver.controller, **_DEV)
            layout.addWidget(self.progress)
            self.progress.refresh_button.hide()
            self.candidates = QComboBox()
            self.candidates.setPlaceholderText("Select a recorded eligible candidate")
            layout.addWidget(self.candidates)
            self.feedback = QLabel()
            self.feedback.setWordWrap(True)
            self.feedback.setTextFormat(Qt.TextFormat.PlainText)
            layout.addWidget(self.feedback)
            actions = QHBoxLayout()
            layout.addLayout(actions)
            self.open_button = QPushButton("Open saved review")
            self.prepare_button = QPushButton("Prepare generated request")
            self.start_button = QPushButton("Confirm generated start")
            self.discard_button = QPushButton("Discard preparation")
            self.close_button = QPushButton("Close review / decide later")
            self.refresh_button = QPushButton("Refresh")
            self.queue_feedback = QLabel()
            self.queue_feedback.setTextFormat(Qt.TextFormat.PlainText)
            self.queue_feedback.setWordWrap(True)
            self.verify_button = QPushButton("Verify generated bytes")
            self.prepare_queue_button = QPushButton("Prepare extraction queue")
            self.enqueue_button = QPushButton("Confirm extraction enqueue")
            for button in (self.open_button, self.prepare_button, self.start_button, self.discard_button,
                           self.close_button, self.refresh_button):
                actions.addWidget(button)
            callbacks = QHBoxLayout()
            layout.addLayout(callbacks)
            self.signal_buttons = {}
            for action, label in (("progress", "Simulate progress"), ("complete", "Simulate completion"),
                                  ("cancel", "Simulate cancellation"), ("fail", "Simulate failure")):
                button = QPushButton(label)
                callbacks.addWidget(button)
                button.clicked.connect(lambda checked=False, a=action: self.perform(lambda item: driver.signal(item, a)))
                self.signal_buttons[action] = button
            queue_actions = QHBoxLayout()
            layout.addLayout(queue_actions)
            for button in (self.verify_button, self.prepare_queue_button, self.enqueue_button):
                queue_actions.addWidget(button)
            layout.addWidget(self.queue_feedback)
            self.verify_button.clicked.connect(lambda: self.perform(driver.verify))
            self.prepare_queue_button.clicked.connect(lambda: self.perform(driver.prepare_queue))
            self.enqueue_button.clicked.connect(lambda: self.perform(driver.enqueue))
            self.open_button.clicked.connect(lambda: self.perform(driver.open_review))
            self.prepare_button.clicked.connect(lambda: self.perform(
                lambda item: driver.prepare(item, self.candidates.currentData())))
            self.start_button.clicked.connect(lambda: self.perform(driver.start))
            self.discard_button.clicked.connect(lambda: self.perform(driver.discard))
            self.close_button.clicked.connect(lambda: self.perform(driver.close_review))
            self.refresh_button.clicked.connect(self.refresh)
            self.progress.table.currentCellChanged.connect(self.select)
            self.candidates.currentIndexChanged.connect(self.update_actions)
            self.select()
            self.refresh_queue()

        def selected(self):
            index = self.progress.table.currentRow()
            snapshot = self.progress.snapshot
            return snapshot.rows[index] if snapshot is not None and 0 <= index < len(snapshot.rows) else None

        def select(self, *_):
            item = self.selected()
            self.candidates.blockSignals(True)
            self.candidates.clear()
            if item is not None and item.can_prepare:
                for decision in item.row.search.selection.decisions:
                    candidate = decision.candidate
                    if decision.status == "eligible":
                        self.candidates.addItem(f"{candidate.title} — {candidate.candidate_id}", candidate.candidate_id)
            self.candidates.setCurrentIndex(-1)
            self.candidates.blockSignals(False)
            self.update_actions()

        def update_actions(self, *_):
            item = self.selected()
            flag = None if item is None else item.row.flag
            self.open_button.setEnabled(item is not None and (item.row.can_open or (
                flag.status == "review_open" and flag.session_open and not item.page_registered and flag.transfer is None)))
            self.prepare_button.setEnabled(item is not None and item.can_prepare and self.candidates.currentIndex() >= 0)
            self.start_button.setEnabled(item is not None and item.can_start)
            self.discard_button.setEnabled(item is not None and item.callback is not None
                and item.callback.phase in ("prepared", "start_uncertain") and flag.transfer is None and flag.session_open)
            self.close_button.setEnabled(item is not None and item.can_close)
            self.verify_button.setEnabled(item is not None and item.kind == "terminal"
                and item.callback.last_action == "complete" and flag.status == "verification_pending")
            self.prepare_queue_button.setEnabled(item is not None and not item.reconciliation_required
                and flag.status == "extraction_intent_ready")
            self.enqueue_button.setEnabled(item is not None and not item.reconciliation_required
                and flag.status == "extraction_queue_prepared")
            for button in self.signal_buttons.values():
                button.setEnabled(item is not None and item.kind == "started")

        def refresh_queue(self):
            try:
                rows = driver.queue_view().rows(kind="extract")
            except _ERRORS as exc:
                self.queue_feedback.setText(f"Queue evidence unavailable: {exc}")
                return
            self.queue_feedback.setText(f"Generated extraction queue: {len(rows)} recorded job(s). "
                + ("; ".join(f"{row.job.demand.job_id}: {row.status}" for row in rows) if rows else "No recorded jobs.")
                + " No worker was dispatched or reservation made.")

        def refresh(self):
            self.progress.refresh()
            self.select()
            self.refresh_queue()

        def perform(self, action):
            item = self.selected()
            if item is None:
                return
            try:
                action(item)
            except _ERRORS as exc:
                self.feedback.setText(f"Action refused: {exc}")
            else:
                self.feedback.setText("Generated action recorded. No real transfer or reservation.")
            self.refresh()

    return ManagedReviewDemoPanel()


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--development-mode", action="store_true", required=True)
    args = parser.parse_args(argv)
    from PySide6.QtWidgets import QApplication
    driver = GeneratedManagedReviewDemo(development_mode=args.development_mode)
    try:
        app = QApplication([])
        panel = create_panel(driver, **_DEV)
        panel.resize(1250, 500)
        panel.show()
        result = app.exec()
        if not driver.unchanged():
            raise RuntimeError("Generated library or reservations changed unexpectedly.")
        return result
    finally:
        driver.close()


if __name__ == "__main__":
    raise SystemExit(main())
