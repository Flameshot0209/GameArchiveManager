"""Compact view over the application-owned dispatcher (no worker ownership)."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QComboBox, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem, QHeaderView, QMessageBox, QDialog, QInputDialog, QFileDialog,
)
from .workspace_tabs import compact_button, ControlMenu
from .persistent_pipeline import STAGES


class ApplicationAcquisitionPanel(QWidget):
    def __init__(self, session):
        super().__init__()
        self.session = session
        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        self.console = QComboBox()
        self.console.setAccessibleName("Console")
        self.start = compact_button(QPushButton("Start Acquisition"))
        self.stop = compact_button(QPushButton("Stop After Current"))
        self.retry = QPushButton("Retry selected failed job")
        self.discover = compact_button(QPushButton("Find Vimm Releases..."))
        self.discover.clicked.connect(self._discover_vimm)
        self.configure = QPushButton("Sources & Destination...")
        self.configure.clicked.connect(self._configure)
        self.scheduling = QPushButton("Scheduling Mode...")
        self.scheduling.clicked.connect(self._scheduling)
        self.alternate = QPushButton("Use Another Drive...")
        self.alternate.clicked.connect(self._alternate)
        self.capacity = QPushButton("Storage Capacity...")
        self.capacity.clicked.connect(self._show_capacity)
        self.source_sizes = QPushButton("Source Sizes...")
        self.source_sizes.clicked.connect(self._show_source_sizes)
        self.export_corrections = QPushButton("Export Unmatched Games...")
        self.export_corrections.clicked.connect(self._export_corrections)
        self.import_corrections = QPushButton("Import Source Corrections...")
        self.import_corrections.clicked.connect(self._import_corrections)
        self.stage_controls = {stage: QPushButton() for stage in STAGES}
        for stage, button in self.stage_controls.items():
            button.clicked.connect(lambda checked=False, name=stage: self._toggle_stage(name))
        self.tools = ControlMenu("\u2630 Advanced", [(self.configure, self.scheduling, self.capacity, self.source_sizes), (self.export_corrections,self.import_corrections), tuple(self.stage_controls.values()), (self.retry, self.alternate)], self)
        for widget in (self.console, self.start, self.stop, self.discover, self.tools):
            controls.addWidget(widget)
        controls.addStretch()
        layout.addLayout(controls)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(("Game", "Console", "Download", "Extraction + artwork", "Artwork"))
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, 1)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self._last = None
        self._plan = ()
        self.start.clicked.connect(self._start)
        self.stop.clicked.connect(self._stop)
        self.retry.clicked.connect(self._retry)
        self.table.itemSelectionChanged.connect(self._update_retry)
        self.console.currentTextChanged.connect(self._console_changed)
        self.reload_plan()
        self.refresh()

    def reload_plan(self, *, records=None, affected_platforms=None):
        selected = self.console.currentText()
        if records is None:
            records = self.session.adapter.load()
        consoles = sorted({version["platform"] for game in records for version in game["versions"]})
        existing=[self.console.itemText(i) for i in range(self.console.count())]
        if existing!=consoles:
            self.console.blockSignals(True)
            self.console.clear()
            self.console.addItems(consoles)
            if selected in consoles:
                self.console.setCurrentText(selected)
            self.console.blockSignals(False)
        if (affected_platforms is None or selected != self.console.currentText()
                or self.console.currentText() in affected_platforms):
            self._console_changed()

    def _console_changed(self, *_):
        name = self.console.currentText()
        self._plan = self.session.prepare(name) if name else ()
        self._last = None
        self.refresh()

    def _start(self):
        try:
            state = self.session.pipeline.worker_state()
            if state != "stopped":
                return
            self.session.queue_console(self.console.currentText())
            self.session.start()
            self._last = None
            self.refresh()
        except (OSError, ValueError, RuntimeError) as exc:
            self.status.setText(f"Acquisition not started: {exc}")

    def _discover_vimm(self):
        from .vimm_discovery import PLATFORMS
        from .vimm_discovery_dialog import VimmDiscoveryDialog
        try:
            platform = self.console.currentText()
            if platform not in PLATFORMS:
                self.status.setText("Vimm's public catalog does not cover this console.")
                return
            snapshot = self.session.pending(platform)
            versions = tuple(row.version for row in snapshot.rows if row.status == "pending")
            if not versions:
                self.status.setText("No pending preferred versions for discovery.")
                return
            VimmDiscoveryDialog(platform, versions, snapshot.library.catalog.aliases, self).exec()
        except (OSError, ValueError, RuntimeError) as exc:
            self.status.setText(f"Discovery unavailable: {exc}")

    def _configure(self):
        from .application_profile_dialog import ApplicationProfileDialog
        try:
            dialog = ApplicationProfileDialog(self.session, self)
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self._last = None
                self.refresh()
        except (OSError, ValueError, TypeError, RuntimeError) as exc:
            QMessageBox.warning(self, "Settings unavailable", str(exc))

    def _alternate(self):
        selected = self._selected()
        if not selected:
            return
        current = self.console.currentText()
        waiting = tuple(j.job_id for j in self.session.pipeline.jobs() if j.request.get("platform")==current
                        and j.stage=="extract" and j.state=="pending" and
                        (j.error or "").startswith("Waiting for output space:"))
        ids = (selected,)
        if selected in waiting and len(waiting)>1:
            choice,ok = QInputDialog.getItem(self,"Alternate Output","Which extraction jobs?",
                ("Selected game",f"All {len(waiting)} waiting games in this console"),0,False)
            if not ok:
                return
            if choice!="Selected game":
                ids=waiting
        folder = QFileDialog.getExistingDirectory(self,"Choose Alternate Extraction Folder")
        if not folder:
            return
        try:
            review = self.session.preview_alternate_queue(ids,folder)
            output=sum(row.bytes_required for row in review)
            allowance=sum(row.overhead for row in review)
            available=min(row.available for row in review)
            answer = QMessageBox.question(self,"Use Alternate Output",
                f"Restart {len(review)} extraction(s) from zero in {review[0].target}?\n"
                f"Output: {output:,} bytes; safety allowance: {allowance:,} bytes.\n"
                f"Available: {available:,} bytes. Downloaded ZIPs remain; other games stay unchanged.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return
            result = self.session.confirm_alternate_queue(review,confirmed=True)
            self._last=None
            self.refresh()
            self.status.setText(result)
        except (OSError,ValueError,RuntimeError) as exc:
            self.status.setText(f"Alternate output refused: {exc}")

    def _export_corrections(self):
        from .source_corrections import export_bundle
        folder = QFileDialog.getExistingDirectory(self,"Choose correction bundle destination")
        if not folder:
            return
        try:
            result=export_bundle(self.session,self.console.currentText(),folder)
            QMessageBox.information(self,"Correction bundle created",str(result/"GAM_Source_Corrections.zip"))
        except (OSError, ValueError, RuntimeError, TypeError) as exc:
            QMessageBox.warning(self,"Export unavailable",str(exc))

    def _import_corrections(self):
        from .source_corrections import read_corrections, plan_corrections, apply_corrections
        from PySide6.QtWidgets import QPlainTextEdit, QDialogButtonBox
        path,_=QFileDialog.getOpenFileName(self,"Choose reviewed source corrections","","CSV (*.csv)")
        if not path:
            return
        try:
            platform=self.console.currentText()
            rows=read_corrections(path)
            reviewed=plan_corrections(self.session,platform,rows)
            if not reviewed[2]:
                raise ValueError("No high-confidence standalone corrections to approve")
            dialog=QDialog(self)
            dialog.setWindowTitle("Review exact source replacements")
            dialog.resize(650,400)
            layout=QVBoxLayout(dialog)
            layout.addWidget(QLabel("Only the authorized source listing changes. Library titles and archive status stay unchanged. Restart GAM after saving."))
            details=QPlainTextEdit()
            details.setReadOnly(True)
            details.setPlainText("\n\n".join(f"{title}  -->  {listing}\nEvidence: {evidence}" for _,_,listing,title,_,evidence in reviewed[2]))
            layout.addWidget(details)
            controls=QDialogButtonBox(QDialogButtonBox.StandardButton.Ok|QDialogButtonBox.StandardButton.Cancel)
            controls.button(QDialogButtonBox.StandardButton.Ok).setText("Approve source mappings")
            controls.accepted.connect(dialog.accept)
            controls.rejected.connect(dialog.reject)
            layout.addWidget(controls)
            if dialog.exec()==QDialog.DialogCode.Accepted:
                count=apply_corrections(self.session,platform,rows,reviewed)
                self._last=None
                self.refresh()
                QMessageBox.information(self,"Source mappings saved",f"{count} mappings saved. Restart GAM to retry with the corrected catalog.")
        except (OSError,ValueError,RuntimeError,TypeError,KeyError) as exc:
            QMessageBox.warning(self,"Corrections not saved",str(exc))

    def _show_source_sizes(self):
        from .source_size_dialog import SourceSizeDialog
        if self.session.pipeline.worker_state() != "stopped" or self.session.profile_restart_required:
            return
        releases = tuple(release for _, release in self.session.prepare(self.console.currentText()) if release is not None)
        SourceSizeDialog(releases, getattr(self.session.transport, "probe_size", None), self.session.max_download, self).exec()

    def _show_capacity(self):
        if self.session.stages is not None:
            from .storage_capacity_dialog import StorageCapacityDialog
            dialog = StorageCapacityDialog(self.session.stages,self,digital=self.session.digital)
            dialog.exec()

    def _scheduling(self):
        try:
            shared = self.session.shared_storage()
            options = ("Automatic", "Parallel", "Synchronized")
            modes = ("auto", "parallel", "synchronized")
            recommended = "Synchronized (shared volume)" if shared else "Parallel (separate volumes)"
            choice, accepted = QInputDialog.getItem(self, "Acquisition scheduling",
                "Recommended: " + recommended +
                "\nSynchronized completes extraction before the next download. Unknown sizes use configured limits.",
                options, modes.index(self.session.pipeline.scheduling_mode), False)
            if not accepted:
                return
            mode = modes[options.index(choice)]
            confirmed = False
            if mode == "parallel" and shared:
                confirmed = QMessageBox.question(self, "Shared storage",
                    "Parallel download and extraction may reduce shared-drive performance or wait for space. "
                    "Continue anyway?", QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                    QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes
                if not confirmed:
                    return
            self.session.pipeline.configure_scheduling(mode, shared_volume=shared, confirmed=confirmed)
            self._last = None
            self.refresh()
        except (OSError, ValueError, RuntimeError) as exc:
            self.status.setText(f"Scheduling change refused: {exc}")

    def _stop(self):
        self.session.pipeline.request_stop()
        self.refresh()

    def _toggle_stage(self, stage):
        try:
            paused = stage in self.session.pipeline.paused_stages()
            self.session.pipeline.set_stage_paused(stage, not paused)
            self._last = None
            self.refresh()
        except (OSError, ValueError, RuntimeError) as exc:
            self.status.setText(f"Queue control refused: {exc}")

    def _selected(self):
        item = self.table.item(self.table.currentRow(), 0)
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _update_retry(self):
        selected = self._selected()
        self.alternate.setEnabled(bool(selected and self.session.pipeline.worker_state()=="stopped"
            and any(j.job_id==selected and j.stage=="extract" and j.state in ("pending","failed")
                    for j in self.session.pipeline.jobs())))
        self.retry.setEnabled(bool(selected and any(
            job.job_id == selected and job.state == "failed" for job in self.session.pipeline.jobs())))

    def _retry(self):
        try:
            selected = self._selected()
            if selected:
                self.session.pipeline.retry(selected)
                self._last = None
                self.refresh()
        except (OSError, RuntimeError, ValueError) as exc:
            self.status.setText(f"Retry refused: {exc}")

    @staticmethod
    def _stage_label(job, stage):
        if stage == "extract":
            if "artwork" in job.receipts:
                return "100% · Complete"
            if "extract" in job.receipts:
                return "90% · Artwork pending" if job.state != "failed" else "90% · Artwork needs review"
            if stage == job.stage and job.state == "running" and job.bytes_total:
                return f"{min(89, int(90 * job.bytes_done / job.bytes_total))}% · Extracting"
        if stage in job.receipts:
            return "Complete"
        if stage == job.stage:
            if job.state == "pending" and job.error:
                if stage == "download" and job.error.startswith("Waiting for download space:"):
                    return "Waiting for download space"
                if stage == "extract" and job.error.startswith("Waiting for output space:"):
                    return "Waiting for output space"
            if stage == "download" and job.state == "running":
                if job.bytes_total:
                    return f"{min(99, int(100 * job.bytes_done / job.bytes_total))}% · Running"
                if job.bytes_done:
                    return f"{job.bytes_done / 1048576:.1f} MiB"
            return {"pending": "Queued", "running": "Running",
                    "failed": "Needs review", "complete": "Complete"}[job.state]
        return "Waiting"

    def refresh(self, jobs=None):
        jobs = self.session.pipeline.jobs() if jobs is None else jobs
        state = self.session.pipeline.worker_state()
        console = self.console.currentText()
        relevant = tuple(job for job in jobs if job.request["platform"] == console)
        active_ids = {job.version_id for job in relevant}
        paused = self.session.pipeline.paused_stages()
        labels = {"download":"downloads", "extract":"extraction", "artwork":"artwork retrieval"}
        for stage, button in self.stage_controls.items():
            button.setText(("Resume " if stage in paused else "Pause after current: ") + labels[stage])
        signature = (state, console, relevant, self._plan, self.session.profile_restart_required, paused, self.session.pipeline.scheduling_mode)
        self.start.setEnabled(bool(console) and self.session.destination is not None and state == "stopped" and not self.session.archive_review_lock.locked()
            and not self.session.profile_restart_required and (
            any(release is not None and row.version.version_id not in active_ids
                for row, release in self._plan)
            or any(job.state == "pending" for job in jobs)))
        self.stop.setEnabled(state == "running")
        self.discover.setEnabled(bool(console) and any(row.status == "pending" for row,_ in self._plan))
        self.configure.setEnabled(state == "stopped")
        self.capacity.setEnabled(self.session.stages is not None)
        self.source_sizes.setEnabled(state == "stopped" and not self.session.profile_restart_required
                                     and any(release is not None for _, release in self._plan))
        corrections_ready=(state=="stopped" and not self.session.profile_restart_required and self.session.destination is not None
                           and any(release is None for _,release in self._plan))
        self.export_corrections.setEnabled(corrections_ready)
        self.import_corrections.setEnabled(corrections_ready)
        self.scheduling.setEnabled(state == "stopped" and self.session.destination is not None)
        self.scheduling.setText("Scheduling: " + self.session.pipeline.scheduling_mode.title() + "...")
        if signature == self._last:
            return
        selected = self._selected()
        self._last = signature
        def job_title(job):
            package=job.request.get("package")
            if package:
                return package["name"] + " (" + str(len(package["members"])) + " games)"
            return job.request["title"]
        def job_tip(job):
            package=job.request.get("package")
            titles="; ".join(m["title"] for m in package["members"]) if package else ""
            return " | ".join(value for value in (titles,job.error) if value)
        rows = [(job_title(job), job.request["platform"],
                 *(self._stage_label(job, stage) for stage in STAGES), job.job_id, job_tip(job))
                for job in relevant]
        rows.extend(((release.package_name + " (" + str(len(release.package_members)) + " games)") if release and release.package_members else row.version.title, row.version.platform,
                     "Ready" if release else "Source unavailable", "Waiting", "Waiting", None,
                     "; ".join(m.title for m in release.package_members) if release and release.package_members else None)
                    for row, release in self._plan if row.version.version_id not in active_ids)
        self.table.blockSignals(True)
        self.table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            for column, value in enumerate(row[:5]):
                item = self.table.item(index,column)
                if item is None:
                    item = QTableWidgetItem(value)
                    self.table.setItem(index,column,item)
                elif item.text()!=value:
                    item.setText(value)
                if column == 0 and item.data(Qt.ItemDataRole.UserRole)!=row[5]:
                    item.setData(Qt.ItemDataRole.UserRole,row[5])
                if item.toolTip()!=(row[6] or ""):
                    item.setToolTip(row[6] or "")
            if selected and selected == row[5]:
                self.table.selectRow(index)
        self.table.blockSignals(False)
        self.status.setText(f"{state.capitalize()} · {sum(j.state == 'complete' for j in relevant)} complete · "
                            f"{sum(j.state == 'failed' for j in relevant)} need review"
                            + (f" · {len(self.session.relocation_issues)} relocated records need review"
                               if self.session.relocation_issues else ""))
        if self.session.pipeline.scheduling_mode == "synchronized" or (
                self.session.pipeline.scheduling_mode == "auto" and self.session.pipeline.effective_scheduling_mode == "synchronized"):
            if any(job.stage == "extract" and job.state != "complete" for job in jobs):
                self.status.setText(self.status.text() + " | Next download waits for extraction and cleanup")
        if paused:
            self.status.setText(self.status.text() + " | Paused: " + ", ".join(labels[stage] for stage in paused))
        if self.session.profile_restart_required:
            self.status.setText("Source settings saved. Restart GAM to apply them.")
        elif self.session.profile_issue:
            self.status.setText(self.session.profile_issue)
        self._update_retry()
