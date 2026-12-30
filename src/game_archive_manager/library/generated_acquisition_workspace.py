"""Main-window acquisition integration, explicitly generated-only.

A read-only generated library, exact saved-review navigation, real isolated
Qt browser requests and a same-store read-only extraction queue. No supplied
database path, production source, archive or download directory. Explicit generated extraction only.
"""
import sqlite3
from threading import Thread

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (QHBoxLayout, QLabel, QPushButton, QTabWidget, QHeaderView,
                              QVBoxLayout, QWidget, QScrollArea, QFrame, QComboBox, QDialog, QDialogButtonBox, QFormLayout, QCheckBox, QSizePolicy)

from .fixture_qt_managed_review_demo import NativeManagedReviewDemo, NativeManagedReviewPanel, scoped_native_limit
from .native_restart_recovery_panel import NativeRestartRecoveryPanel
from .grid_adapter import LibraryGridAdapter
from .grid_view import MasterLibraryGrid, _PREFERRED_VERSION_ROLE
from .queue_dashboard_panel import QueueDashboardPanel
from .tile_view import _GAME, _DISPLAYED
from .generated_batch_runner import GeneratedBatchRunner, eligible_batch_rows

_DEV = {"development_mode": True}
_ERRORS = (ValueError, PermissionError, RuntimeError, OSError, sqlite3.Error)

# Explicit colors for both foreground and background. Windows may supply a
# light or dark application palette independently of the Master Library theme.
_EVIDENCE_PAGE_STYLE = """
QWidget#generatedReviewTab, QWidget#generatedQueueTab, QWidget#generatedRecoveryTab { background: #222831; }
QLabel, QCheckBox { color: #e3e9f0; }
QCheckBox:disabled { color: #a8b4c0; }
QPushButton { color: #f0f5ff; background: #263c58; border: 1px solid #5886b4;
              border-radius: 4px; padding: 5px 7px; }
QPushButton:hover { background: #345578; }
QPushButton:disabled { color: #a8b4c0; background: #303d4e; border-color: #465669; }
QComboBox, QPlainTextEdit, QTableWidget { background: #1b2636; color: #eff4fd;
    border: 1px solid #52647a; selection-background-color: #1d579d;
    selection-color: #ffffff; }
QComboBox { padding: 4px; }
QComboBox:disabled { color: #a8b4c0; background: #303d4e; }
QComboBox QAbstractItemView { background: #1b2636; color: #eff4fd;
    selection-background-color: #1d579d; selection-color: #ffffff; }
QHeaderView::section { background: #293a52; color: #dfebfb;
    border: 1px solid #334965; padding: 4px; }
QTableCornerButton::section { background: #293a52; border: 1px solid #334965; }
QTableWidget { gridline-color: #34465d; }
QScrollArea, QWidget#generatedReviewScrollBody { background: #222831; border: 0; }
"""


def _label(text=""):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


class GeneratedAcquisitionWorkspace(QWidget):
    """Own the generated evidence and integrate only its exact library identities."""
    recovery_completed = Signal(object, object)
    def __init__(self, *, runtime_run=None, development_mode=False, resource_gate=None):
        if development_mode is not True:
            raise PermissionError("Explicit generated-only acquisition workspace required.")
        if resource_gate is not None and runtime_run is None:
            raise ValueError("A workload gate requires its exact generated runtime run.")
        super().__init__()
        self._closed = False
        self._automatic_recovery = False
        self._runtime_run = runtime_run
        self._resource_gate = resource_gate
        self.driver = NativeManagedReviewDemo(**_DEV, **(
            {} if runtime_run is None else {"runtime_run": runtime_run, "resource_gate": resource_gate}))
        self.driver.setParent(self)
        self.setObjectName("generatedAcquisitionWorkspace")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet("QWidget#generatedAcquisitionWorkspace { background: #191e25; }"
                           "QLabel#workspaceBanner, QLabel#workspaceFeedback { color: #e3e9f0; }"
                           "QLabel#workspaceBanner { font-weight: 600; padding: 4px 0; }"
                           "QTabWidget::pane { border: 1px solid #596473; }"
                           "QTabBar::tab { padding: 8px 16px; }")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(4, 4, 4, 4)
        layout.setSpacing(5)
        if runtime_run is None:
            banner_text = ("Generated acquisition workspace — separate temporary library. "
                           "No original spreadsheet, external source or real archive. Generated extraction requires explicit review.")
        else:
            config = runtime_run.runtime.config
            banner_text = (f"Generated acquisition — {config.mode.title()} runtime: {runtime_run.checked_directory()} | "
                           f"{config.profile.title()}: {self.driver.native_limit} active native review/transfer slot(s). " +
                           ("Shared generated gate covers native transfer, extraction and independently bound recovery. "
                            if resource_gate is not None else "Application-wide limits not yet enforced. ") +
                           "No production data.")
        banner = _label(banner_text)
        banner.setObjectName("workspaceBanner")
        banner.setToolTip(banner_text)
        banner.setText("Generated review — no production data")
        toolbar = QHBoxLayout()
        toolbar.addWidget(banner, 1)
        self.diagnostics_button = QPushButton("☰  Advanced")
        toolbar.addWidget(self.diagnostics_button)
        layout.addLayout(toolbar)
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.tabBar().setUsesScrollButtons(True)
        self.tabs.tabBar().setElideMode(Qt.TextElideMode.ElideRight)
        self.tabs.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        layout.addWidget(self.tabs, 1)
        self.feedback = _label()
        self.feedback.setObjectName("workspaceFeedback")
        layout.addWidget(self.feedback)

        library_tab = QWidget()
        library_tab.setObjectName("generatedLibraryTab")
        library_tab.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        library_tab.setStyleSheet("QWidget#generatedLibraryTab { background: #222831; }")
        library_layout = QVBoxLayout(library_tab)
        self.grid = MasterLibraryGrid()
        self.grid.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        records = LibraryGridAdapter(self.driver.generated.demo.library_path).load()
        self.grid.set_library(records)
        # Exact preferred identifiers only; never select by a title or console label.
        self._library_targets = frozenset((game["id"], version["id"])
            for game in records for version in game["versions"] if version["is_preferred"] is True)
        self._flagged_targets = frozenset((item.row.flag.context.game_id, item.row.flag.context.version_id)
                                          for item in self.driver.controller.capture().rows)
        library_layout.addWidget(self.grid, 1)
        self.review_link = QPushButton("View selected game's saved review")
        self.review_link.setStyleSheet("QPushButton { color: #f0f5ff; background: #245d99; "
                                       "border: 1px solid #5886b4; padding: 7px; border-radius: 4px; }"
                                       "QPushButton:disabled { color: #a8b4c0; background: #303d4e; }")
        self.review_link.clicked.connect(self.open_selected_review)
        library_layout.addWidget(self.review_link)
        self.library_tab = library_tab
        self.tabs.addTab(library_tab, "Library")

        review_tab = QWidget()
        review_tab.setObjectName("generatedReviewTab")
        review_tab.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        review_tab.setStyleSheet(_EVIDENCE_PAGE_STYLE)
        review_layout = QVBoxLayout(review_tab)
        self.review = NativeManagedReviewPanel(self.driver, embedded=True, **_DEV)
        self.review.setObjectName("generatedReviewScrollBody")
        self.review.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.batch = GeneratedBatchRunner(self.driver, self)
        self._displayed_registration = None
        self.batch_status = _label(self.batch.status)
        layout.addWidget(self.batch_status)
        batch_row = QHBoxLayout()
        self.batch_console = QComboBox()
        self.batch_console.addItems(["PS2"])
        self.batch_console.setAccessibleName("Console")
        batch_row.addWidget(self.batch_console)
        self.batch_start = QPushButton("Start Acquisition")
        self.batch_start.clicked.connect(self._choose_batch)
        from .workspace_tabs import compact_button
        batch_row.addWidget(compact_button(self.batch_start))
        self.batch_stop = QPushButton("Stop After Current")
        self.batch_stop.setEnabled(False)
        self.batch_stop.clicked.connect(self.batch.stop_after_current)
        batch_row.addWidget(compact_button(self.batch_stop))
        review_layout.addLayout(batch_row)
        self.review.enable_compact_actions(batch_row)
        self.batch.changed.connect(self._batch_changed)
        self.batch.finished.connect(self._batch_finished)
        self.review_scroll = QScrollArea()
        self.review_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.review_scroll.setWidgetResizable(True)
        self.review_scroll.setWidget(self.review)
        review_layout.addWidget(self.review_scroll, 1)
        self.queue_link = QPushButton("Inspect selected game's recorded extraction job")
        self.queue_link.clicked.connect(self.open_selected_queue_job)
        review_layout.addWidget(compact_button(self.queue_link), 0, Qt.AlignmentFlag.AlignLeft)
        review_layout.addWidget(_label("Generated Puzzle is intentionally unflagged: this test fixture has no matching source for it."))
        self.review_tab = review_tab
        self.tabs.addTab(review_tab, "Acquisition")

        queue_tab = QWidget()
        queue_tab.setObjectName("generatedQueueTab")
        queue_tab.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        queue_tab.setStyleSheet(_EVIDENCE_PAGE_STYLE)
        queue_layout = QVBoxLayout(queue_tab)
        controls = QHBoxLayout()
        self.queue_status = _label("Recorded queue evidence only.")
        controls.addWidget(self.queue_status, 1)
        self.queue_refresh = QPushButton("Refresh queue evidence")
        self.queue_refresh.clicked.connect(self.refresh_queue)
        controls.addWidget(self.queue_refresh)
        self.queue_refresh.hide()
        queue_layout.addLayout(controls)
        self.queue = QueueDashboardPanel(self.driver.generated.queue_view(), **_DEV)
        for column in range(self.queue.table.columnCount()):
            mode = QHeaderView.ResizeMode.Stretch if column == 1 else QHeaderView.ResizeMode.ResizeToContents
            self.queue.table.horizontalHeader().setSectionResizeMode(column, mode)
        self.queue.enable_compact()
        queue_layout.addWidget(self.queue, 1)
        self.queue_tab = queue_tab
        self.tabs.addTab(queue_tab, "Extraction")

        self.recovery = NativeRestartRecoveryPanel(**_DEV)
        self.recovery.setObjectName("generatedRecoveryTab")
        self.recovery.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.recovery.setStyleSheet(_EVIDENCE_PAGE_STYLE)
        self.tabs.addTab(self.recovery, "Restart inspection")
        self.tabs.setTabVisible(self.tabs.indexOf(self.recovery), False)
        self.diagnostics_button.clicked.connect(self._open_diagnostics)
        self.recovery.activity_changed.connect(self._recovery_activity_changed)

        # No cross-tab navigation runs a search, writes a journal or starts a job.
        for signal in (self.grid.tree.itemSelectionChanged, self.grid.tree.currentItemChanged,
                       self.grid.tree.itemCollapsed, self.grid.tree.itemExpanded,
                       self.grid.tiles.itemSelectionChanged, self.grid.tiles.currentItemChanged,
                       self.grid.tiles.model().dataChanged,
                       self.grid.search.textChanged, self.grid.view_selector.currentIndexChanged):
            signal.connect(self._update_library_action)
        self.review.selection_updated.connect(self._update_queue_action)
        self.review.selection_updated.connect(self._update_library_action)
        self.review.selection_updated.connect(self._update_recovery_action)
        self.review.action_finished.connect(self.refresh_queue)
        self.tabs.currentChanged.connect(self._tab_changed)
        self._update_library_action()
        self._update_queue_action()
        self._update_recovery_action()
        self.recovery_completed.connect(self._finish_automatic_recovery)
        if runtime_run is not None:
            QTimer.singleShot(0, self._begin_automatic_recovery)

    def _begin_automatic_recovery(self):
        if self._closed or self.batch.active or self.recovery.busy:
            return
        from .generated_batch_recovery import discover_recoverable_batches, recover_batch_extraction
        try:
            pending = discover_recoverable_batches(self._runtime_run, self._resource_gate)
        except _ERRORS as exc:
            self.feedback.setText(f"Saved extraction recovery unavailable: {exc}")
            return
        if not pending:
            return
        self._automatic_recovery = True
        self.batch_start.setEnabled(False)
        self.diagnostics_button.setEnabled(False)
        self.review.manual_menu.setEnabled(False)
        self.review.manual_toggle.setEnabled(False)
        self._update_recovery_action()
        self.batch_status.setText("Recovering an interrupted generated extraction...")
        def run():
            results = []
            try:
                for path in pending:
                    results.append(recover_batch_extraction(path, self._runtime_run, self._resource_gate, confirmed=True))
                self.recovery_completed.emit(results, None)
            except Exception as exc:
                self.recovery_completed.emit(results, str(exc))
        Thread(target=run, name="gam-batch-recovery", daemon=False).start()

    def _finish_automatic_recovery(self, results, error):
        self._automatic_recovery = False
        self.batch_start.setEnabled(not self.recovery.busy)
        self.diagnostics_button.setEnabled(True)
        self.review.manual_menu.setEnabled(True)
        self.review.manual_toggle.setEnabled(True)
        self._update_recovery_action()
        for placement, receipt, completion in results:
            page = QWidget()
            layout = QVBoxLayout(page)
            label = _label("Recovered generated library — verified fresh extraction")
            label.setToolTip(str(receipt))
            layout.addWidget(label)
            grid = MasterLibraryGrid(page)
            grid.set_library(LibraryGridAdapter(placement.require_library()).load())
            layout.addWidget(grid, 1)
            self.tabs.addTab(page, "Recovered Library")
        if error is not None:
            self.batch_status.setText(f"Recovery needs attention: {error}. Original evidence retained.")
        else:
            self.batch_status.setText(f"Recovered {len(results)} interrupted extraction(s). New verified library available in Recovered Library.")

    def _open_diagnostics(self):
        index = self.tabs.indexOf(self.recovery)
        self.tabs.setTabVisible(index, True)
        self.tabs.setCurrentWidget(self.recovery)

    def _choose_batch(self):
        if self.batch.active or self.recovery.busy or self._automatic_recovery:
            return
        if self.batch.stopped_with_remaining:
            try:
                self.batch.resume_remaining()
            except _ERRORS as exc:
                self.batch_status.setText(f"Resume refused: {exc}")
            return
        try:
            rows = eligible_batch_rows(self.driver)
        except _ERRORS as exc:
            self.batch_status.setText(f"Acquisition unavailable: {exc}")
            return
        if not rows:
            self.batch_status.setText("No fresh eligible generated reviews. See advanced tools for existing evidence.")
            return
        dialog = QDialog(self)
        dialog.setWindowTitle("Authorize Generated Acquisition")
        form = QFormLayout(dialog)
        notice = _label("Generated fixture sources only. Choose an exact candidate when ambiguous. "
                        "The verified internal runtime destination is managed automatically. "
                        "Source ZIP and verification evidence are retained in this review build.")
        form.addRow(notice)
        options = []
        for item, candidates in rows:
            box = QComboBox()
            box.addItem("Skip this game", None)
            for candidate in candidates:
                box.addItem(candidate.candidate_id, candidate.candidate_id)
            if len(candidates) == 1:
                box.setCurrentIndex(1)
            form.addRow(item.row.search.target.title, box)
            options.append((item.row.flag.flag_id, box))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        selected = {flag: box.currentData() for flag, box in options if box.currentData() is not None}
        try:
            self.batch.start(selected, confirmed=True)
        except _ERRORS as exc:
            self.batch_status.setText(f"Acquisition refused: {exc}")

    def _batch_changed(self):
        self.batch_status.setText(self.batch.status)
        registration = self.batch.registration
        if registration is not None and registration is not self._displayed_registration:
            try:
                records = LibraryGridAdapter(registration.require_library()).load()
                self.grid.replace_preserving_view(records)
                self._displayed_registration = registration
                self.batch_status.setToolTip(f"Saved generated library receipt: {self.batch.registration_receipt}")
            except _ERRORS as exc:
                self.feedback.setText(f"Library refresh refused: {exc}")
        active = self.batch.active
        self.batch_start.setEnabled(not active and not self.recovery.busy and not self._automatic_recovery)
        self.batch_start.setText("Resume Acquisition" if self.batch.stopped_with_remaining else "Start Acquisition")
        self.batch_stop.setEnabled(active and not self.batch.stop_requested)
        self.batch_console.setEnabled(not active)
        self.review.manual_menu.setEnabled(not active)
        self.review.manual_toggle.setEnabled(not active)
        self.review.set_manual_details(False) if active else None
        self.diagnostics_button.setEnabled(not active)
        self.review.cancel_extraction_button.setEnabled(False) if active else None
        if self.driver.extraction_active:
            activity = self.driver._extraction_controller.activity
            if activity is not None and activity.progress is not None:
                p = activity.progress
                self.review.extraction_progress.setRange(0, 1000)
                self.review.extraction_progress.setValue(round(1000*p.bytes_completed/p.bytes_total) if p.bytes_total else 0)
                self.review.extraction_progress.setFormat(f"{p.bytes_completed}/{p.bytes_total} bytes")
        self.review.extraction_activity.setText(self.batch.status)
        self.queue_status.setText(self.batch.status)
        self._update_recovery_action()

    def _batch_finished(self):
        self.review.refresh()
        self.refresh_queue()

    def _selected_target(self):
        if self.grid.view_selector.currentIndex() == 1:
            item = self.grid.tiles.currentItem()
            if item is None or item.isHidden() or not item.isSelected():
                return None
            target = (item.data(_GAME), item.data(_DISPLAYED))
        else:
            item = self.grid.tree.currentItem()
            if item is None or item.isHidden() or not item.isSelected():
                return None
            parent = item.parent()
            if parent is not None:
                if parent.isHidden() or not parent.isExpanded():
                    return None
                target = (parent.data(0, Qt.ItemDataRole.UserRole), item.data(0, Qt.ItemDataRole.UserRole))
            else:
                target = (item.data(0, Qt.ItemDataRole.UserRole), item.data(0, _PREFERRED_VERSION_ROLE))
        if not all(isinstance(value, str) and value for value in target):
            return None
        return target if target in self._library_targets else None

    def _update_library_action(self, *_):
        self.review_link.setEnabled(not self._closed and not self.recovery.busy and not self.driver.extraction_active
                                    and self._selected_target() in self._flagged_targets)

    def open_selected_review(self):
        """Resolve the currently visible exact Master Library version to its existing flag."""
        if self._closed:
            return False
        if self.recovery.busy:
            self.feedback.setText("Collect the separate recovery inspection before opening another saved review.")
            return False
        if self.driver.extraction_active:
            self.feedback.setText("Collect the active generated extraction before opening another saved review.")
            return False
        try:
            target = self._selected_target()
            if target is None or not self.driver.generated.unchanged():
                raise ValueError("Exact unchanged generated library and visible preferred version required.")
            captured = self.driver.controller.capture()
            matches = [item for item in captured.rows
                       if (item.row.flag.context.game_id, item.row.flag.context.version_id) == target]
            if len(matches) != 1:
                raise ValueError("No unique saved review for this exact version.")
            item = matches[0]
            if not self.review.select_flag(item.row.flag.flag_id):
                raise ValueError("Saved review changed; refresh before navigating.")
            # The panel has refreshed; do not navigate on a mixed revision.
            if self.review.selected() != item or self.driver.controller.capture() != captured:
                raise ValueError("Saved review changed; refresh before navigating.")
        except _ERRORS as exc:
            self.feedback.setText(f"Review navigation refused: {exc}")
            return False
        self.tabs.setCurrentWidget(self.review_tab)
        if self.review.selected() != item:
            self.tabs.setCurrentWidget(self.library_tab)
            self.feedback.setText("Review navigation refused: displayed review changed while opening tab.")
            return False
        self.feedback.setText("Saved review selected. Opening and authorizing a transfer remain separate actions.")
        return True

    def _update_queue_action(self, *_):
        item = self.review.selected()
        flag = None if item is None else item.row.flag
        self.queue_link.setEnabled(not self._closed and not self.recovery.busy and not self.driver.extraction_active and item is not None
            and not item.reconciliation_required and flag.status == "extraction_queued"
            and flag.queue_receipt is not None and flag.extraction_intent is not None)

    def refresh_queue(self):
        """Replace only with a validated current same-store advisory snapshot."""
        if self._closed:
            return False
        self.queue_refresh.setEnabled(not self.recovery.busy and not self.driver.extraction_active)
        if self.recovery.busy:
            self.queue.hide()
            self.queue_status.setText("Separate recovery inspection active — refresh current queue evidence after collection.")
            return False
        if self.driver.extraction_active:
            self.queue.hide()
            self.queue_status.setText("Generated extraction active — recorded queue evidence refreshes after the outcome.")
            return False
        try:
            snapshot = self.driver.generated.queue_view()
            titles = {}
            for item in self.driver.controller.capture().rows:
                intent = item.row.flag.extraction_intent
                if intent is not None:
                    titles[intent.demand.job_id] = item.row.search.target.title
            self.queue.set_titles(titles)
            self.queue.set_snapshot(snapshot)
        except _ERRORS as exc:
            # Do not present the previous snapshot as current when refresh failed.
            self.queue.hide()
            self.queue_status.setText(f"Queue evidence unavailable; refresh explicitly. {exc}")
            return False
        self.queue.show()
        self.queue_status.setText("Current recorded queue evidence — navigation does not start a worker.")
        return True

    def open_selected_queue_job(self):
        """Validate both decision acknowledgement and current same-store job before selection."""
        if self._closed:
            return False
        if self.recovery.busy:
            self.feedback.setText("Collect the separate recovery inspection before opening current queue evidence.")
            return False
        if self.driver.extraction_active:
            self.feedback.setText("Collect the active generated extraction before inspecting its recorded queue evidence.")
            return False
        try:
            item = self.review.selected()
            if (item is None or not self.review.table.currentItem()
                    or not self.review.table.currentItem().isSelected()):
                raise ValueError("Select one visible review row.")
            current = self.driver.generated._current(item)
            flag = current.row.flag
            if (current.reconciliation_required or flag.status != "extraction_queued"
                    or flag.queue_receipt is None or flag.extraction_intent is None):
                raise ValueError("Exact acknowledged extraction queue receipt required.")
            journal = self.driver.generated.queue
            observation = self.driver.generated.demo.journal.inspect_fixture_queue(flag.flag_id, journal, **_DEV)
            if (observation.status != "acknowledged" or observation.job is None
                    or observation.decision_revision != current.row.revision):
                raise ValueError("Extraction receipt changed or requires reconciliation.")
            if not self.refresh_queue():
                raise ValueError("Current queue evidence unavailable.")
            snapshot = self.queue.snapshot
            if (snapshot.plan.journal_revision != observation.job_revision
                    or not any(r.job == observation.job for r in snapshot.rows(kind="extract"))
                    or self.driver.generated._current(current) != current
                    or self.driver.generated.queue_view() != snapshot):
                raise ValueError("Decision or queue evidence changed during navigation.")
            self.tabs.setCurrentWidget(self.queue_tab)
            # Tab refresh may have observed a different snapshot; check again.
            if self.queue.isHidden() or self.queue.snapshot != snapshot:
                raise ValueError("Queue evidence changed while opening tab.")
            self.queue.select_recorded_job(observation.job)
        except _ERRORS as exc:
            self.feedback.setText(f"Queue navigation refused: {exc}")
            return False
        self.feedback.setText("Exact recorded extraction job selected. Navigation does not reserve storage or start a worker.")
        return True

    def _update_recovery_action(self, *_):
        self.recovery.set_blocked(self._closed or self.batch.active or self._automatic_recovery or not self.driver.can_close)

    def _recovery_activity_changed(self, busy):
        # Do not let this generated workspace start another reviewed operation
        # while inspecting independently retained evidence. The child still
        # requires the actual cross-process gate and verifies the observed stores.
        if busy:
            self._open_diagnostics()
        self.batch_start.setEnabled(not busy and not self.batch.active)
        for page in (self.library_tab, self.review_tab, self.queue_tab):
            self.tabs.setTabEnabled(self.tabs.indexOf(page), not busy)
        self.queue_refresh.setEnabled(not busy and not self.driver.extraction_active)
        self._update_library_action()
        self._update_queue_action()

    def _tab_changed(self, index):
        if self.tabs.widget(index) is self.recovery:
            self._update_recovery_action()
        elif self.tabs.widget(index) is self.queue_tab:
            self.refresh_queue()
        elif self.tabs.widget(index) is self.review_tab:
            self.review.refresh()

    def shutdown(self):
        """Refuse main-window exit while any visible review or native request is live."""
        if self._closed:
            return True
        if self._automatic_recovery:
            self.feedback.setText("Wait for the automatic generated recovery to finish before exiting.")
            return False
        if self.batch.active:
            self.batch.stop_after_current()
            self.feedback.setText("Stopping after the active acquisition. Close again when it finishes.")
            return False
        if self.recovery.busy:
            self.feedback.setText("Wait for the separate generated recovery inspection to stop before exiting.")
            self.tabs.setCurrentWidget(self.recovery)
            return False
        if not self.review.close():
            self.feedback.setText("Close visible reviews and cancel or finish active generated transfers and extraction before exiting.")
            self.tabs.setCurrentWidget(self.review_tab)
            return False
        self._closed = True
        self._update_recovery_action()
        for locator in self.driver.retained_download_locators:
            print("Retained download locator:", locator, flush=True)
        if self.driver.retained_directories:
            print("Retained generated evidence:", *self.driver.retained_directories, sep="\n", flush=True)
        return True


def main(argv=None):
    import argparse
    from PySide6.QtCore import QCoreApplication, QEvent, QTimer
    from PySide6.QtWidgets import QApplication
    from ..app import MainWindow

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--development-mode", action="store_true", required=True)
    parser.add_argument("--smoke", action="store_true",
                        help="Open and safely close the isolated generated workspace; do not start a transfer.")
    parser.add_argument("--runtime-root", help="Explicit absolute generated runtime root, never a real archive directory")
    parser.add_argument("--runtime-mode", choices=("standard", "portable"))
    parser.add_argument("--runtime-profile", choices=("conservative", "balanced", "performance"))
    parser.add_argument("--runtime-id", help="Expected UUID of an existing generated runtime; otherwise create a new root")
    parser.add_argument("--workload-receipt", help="Exact independently retained workload gate receipt for an existing runtime")
    parser.add_argument("--confirm-runtime-run", action="store_true", help="Confirm a new generated fixture run")
    args = parser.parse_args(argv)
    runtime_run = None
    resource_gate = None
    if any(value is not None for value in (args.runtime_root, args.runtime_mode, args.runtime_profile,
                                            args.runtime_id, args.workload_receipt)) or args.confirm_runtime_run:
        if not (args.runtime_root and args.runtime_mode and args.runtime_profile and args.confirm_runtime_run):
            parser.error("Explicit runtime root, mode, profile and new-run confirmation are required together.")
        from pathlib import Path
        from ..core.runtime_root import RuntimeConfig, RuntimeRoot
        from ..core.runtime_run import RuntimeFixtureRun
        from ..core.runtime_workload_gate import RuntimeWorkloadGate
        try:
            config = RuntimeConfig(args.runtime_mode, args.runtime_profile)
            scoped_native_limit(config.profile)  # Refuse before creating a runtime or run.
            if args.runtime_id is None:
                if args.workload_receipt is not None:
                    raise ValueError("Do not supply a prior workload receipt for a new runtime.")
                runtime = RuntimeRoot.create(Path(args.runtime_root), config, confirmed=True, **_DEV)
                resource_gate = RuntimeWorkloadGate.create(runtime, confirmed=True, **_DEV)
            else:
                if args.workload_receipt is None:
                    raise ValueError("Existing runtime requires its independent workload receipt. No gate will be adopted or reset.")
                runtime = RuntimeRoot.open(Path(args.runtime_root), args.runtime_id, config, **_DEV)
                resource_gate = RuntimeWorkloadGate.open(runtime, args.workload_receipt, confirmed=True, **_DEV)
            print("GENERATED_WORKLOAD_RECEIPT=" + resource_gate.receipt(), end="", flush=True)
            runtime_run = RuntimeFixtureRun.create(runtime, confirmed=True, resource_gate=resource_gate, **_DEV)
        except (ValueError, OSError, RuntimeError, TypeError) as exc:
            parser.error("Generated runtime refused: " + str(exc))
        # Retained separately from locators, never inferred or automatically
        # inserted into a recovery operation. UI also offers explicit copy.
        print("GENERATED_RUNTIME_RECEIPT=" + runtime_run.receipt(), flush=True)
    from ..startup import configure_windows_identity, application_icon
    configure_windows_identity()
    app = QApplication([])
    app.setApplicationName("Game Archive Manager")
    app.setWindowIcon(application_icon())
    window = MainWindow(generated_acquisition_mode=args.development_mode, **(
        {} if runtime_run is None else {"generated_runtime_run": runtime_run,
                                        "generated_acquisition_resource_gate": resource_gate}))
    workspace = window.acquisition_workspace
    if workspace is None or not workspace.driver.generated.unchanged():
        raise RuntimeError("Expected an unchanged isolated generated acquisition workspace.")
    print(f"GENERATED_REVIEW_LIBRARY={workspace.driver.generated.demo.library_path}", flush=True)
    print("Generated fixtures only; no production library, external source, or real archive.", flush=True)
    window.show()
    if args.smoke:
        def close_smoke():
            # Close through the application's normal lifetime gate, not app.quit().
            if not window.close():
                app.exit(1)
        QTimer.singleShot(150, close_smoke)
    result = app.exec()
    if not workspace.shutdown():
        raise RuntimeError("Generated acquisition workspace still has active native evidence.")
    if args.smoke and (result != 0 or not workspace._closed or window.isVisible()
                       or not workspace.driver.generated.unchanged()):
        raise RuntimeError("Generated acquisition smoke did not close cleanly with unchanged fixture data.")
    window.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    if args.smoke:
        print("GENERATED_ACQUISITION_SMOKE_CLOSED", flush=True)
    return result


if __name__ == "__main__":
    raise SystemExit(main())
