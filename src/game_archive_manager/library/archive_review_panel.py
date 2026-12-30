"""Development-only archive discovery/review panel for an exact fixture scope.

The backend owns validation and persistence. No normal-library wiring, arbitrary
directory picker, implicit scans, file deletion or content verification.
Long-running inventory, database and accounting operations run off the UI thread.
"""
from __future__ import annotations

from PySide6.QtCore import QThread, Qt
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QMessageBox, QPlainTextEdit, QPushButton, QSplitter, QVBoxLayout, QWidget,
    QScrollArea, QFrame,
)

from .archive_association_review import ArchiveReviewSession
from .archive_inventory import InventoryScope
from .archive_matching import _text
from .archive_storage_accounting import AccountingRequest, account_archive_storage
from .drive_identity import ArchiveLocation, DriveRegistryView
from .archive_verification_provenance import report_archive_verification
from .persistent_archive_associations import (
    AssociationEvidence, PersistentArchiveAssociations, ReconciliationPlan, _collect,
)


def _target_label(target):
    detail = f" — {target.edition}" if target.edition else ""
    members = f" — {len(target.member_version_ids)} member versions" if target.kind == "package" else ""
    return f"{target.title} [{target.platform}{detail}] ({target.kind}: {target.target_id}){members}"


def _plain_label(text=""):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    return label


class _Job(QThread):
    def __init__(self, task, parent):
        super().__init__(parent)
        self.task = task
        self.value = None
        self.error = None

    def run(self):
        try:
            self.value = self.task()
        except Exception as exc:
            self.error = f"{type(exc).__name__}: {exc}"


class ArchiveReviewPanel(QWidget):
    """One explicitly bound development store and bounded inventory scope.

    Injected providers are trusted synthetic inputs. Native inventory remains
    constrained by the store to its isolated fixture subdirectory. The caller
    supplies a volume view; native sampling rechecks the volume before access.
    Closing discards unsaved decisions; a running operation must finish first.
    """

    def __init__(self, *, store, namespace, view, scope, platform, provider=None,
                 development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit development-only archive review opt-in required.")
        if type(view) is not DriveRegistryView or type(scope) is not InventoryScope:
            raise ValueError("Exact fixture volume view and inventory scope required.")
        platform = _text(platform, "platform")
        location = ArchiveLocation(scope.volume_id, scope.directory[3:])
        if view.locate_path(scope.directory) != location or scope.directory not in view.resolve_candidates(location):
            raise ValueError("Fixture scope does not match current volume evidence.")
        super().__init__()
        self.setObjectName("developmentArchiveReview")
        self.setWindowTitle("Development Archive Discovery and Review")
        self.resize(1200, 800)
        self._store = PersistentArchiveAssociations.open(store, namespace, development_mode=True)
        self._view, self._scope, self._platform, self._provider = view, scope, platform, provider
        self._job = None
        self._operation = None
        self._closed = False
        self.session = None
        self.preview = None
        self.last_result = None
        self.last_accounting = None
        self.last_provenance = None
        self._active_history = None
        self._active_rows = ()

        # The complete review remains reachable when display scaling leaves
        # less vertical desktop space than the form's natural minimum height.
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.content_scroll = QScrollArea()
        self.content_scroll.setWidgetResizable(True)
        self.content_scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        self.content_scroll.setWidget(content)
        outer.addWidget(self.content_scroll)
        layout = QVBoxLayout(content)
        layout.addWidget(_plain_label(
            "DEVELOPMENT FIXTURE ONLY — no production library writes or archive content verification.\n"
            f"Directory: {scope.directory} | Volume: {scope.volume_id}\n"
            f"Platform: {platform} | Extensions: {', '.join(scope.extensions)} | "
            f"Limits: {scope.max_entries} entries, {scope.max_depth} depth, {scope.max_candidates} candidates\n"
            f"Inventory: {'simulated fixture provider' if provider is not None else 'native fixture metadata'}\n"
            f"Association store: {store.path}\n"
            "Closing discards unsaved choices. Confirmed reviews remain in the isolated store."
        ))
        self.authorization = QCheckBox("Authorize metadata inventory of the exact fixture scope above")
        layout.addWidget(self.authorization)
        toolbar = QHBoxLayout()
        layout.addLayout(toolbar)
        self.scan_button = QPushButton("Discover archives")
        self.reset_button = QPushButton("Discard unsaved review")
        self.account_button = QPushButton("Refresh active storage totals")
        for button in (self.scan_button, self.reset_button, self.account_button):
            toolbar.addWidget(button)

        management = QHBoxLayout()
        layout.addLayout(management)
        self.inspect_button = QPushButton("Inspect active registrations")
        self.provenance_button = QPushButton("Historical verification")
        self.registered = QComboBox()
        self.registered.setAccessibleName("Exact active registered archive location")
        self.registered.addItem("Refresh active registrations first", None)
        management.addWidget(self.inspect_button)
        management.addWidget(self.registered, 1)
        management.addWidget(self.provenance_button)
        correction = QHBoxLayout()
        layout.addLayout(correction)
        self.reconcile_reason = QLineEdit()
        self.reconcile_reason.setAccessibleName("Association correction reason")
        self.reconcile_reason.setPlaceholderText("Required reason for replacement or unregister")
        self.remove_button = QPushButton("Preview unregister")
        self.replace_button = QPushButton("Preview replacement from review")
        correction.addWidget(self.reconcile_reason, 1)
        correction.addWidget(self.remove_button)
        correction.addWidget(self.replace_button)
        layout.addWidget(_plain_label("Unregister changes the association only; it never deletes a file. "
            "For replacement, inspect registrations first, discover and review one replacement at the exact "
            "location, and skip/defer all other candidates."))

        split = QSplitter(Qt.Orientation.Horizontal)
        layout.addWidget(split, 2)
        self.files = QListWidget()
        self.files.setAccessibleName("Discovered archive paths")
        split.addWidget(self.files)
        detail = QWidget()
        split.addWidget(detail)
        split.setStretchFactor(1, 2)
        controls = QVBoxLayout(detail)
        self.evidence = QPlainTextEdit()
        self.evidence.setReadOnly(True)
        self.evidence.setAccessibleName("Selected archive and matching evidence")
        controls.addWidget(self.evidence, 2)
        controls.addWidget(_plain_label("Decision"))
        self.action = QComboBox()
        for label, value in (("Choose an action", None), ("Approve automatic suggestion", "approve"),
                             ("Choose existing catalog target manually", "manual_approve"),
                             ("Skip", "skip"), ("Defer", "defer")):
            self.action.addItem(label, value)
        controls.addWidget(self.action)
        self.target = QComboBox()
        self.target.setAccessibleName("Exact game version or package")
        controls.addWidget(self.target)
        self.reason = QLineEdit()
        self.reason.setPlaceholderText("Required reason for this decision")
        self.reason.setAccessibleName("Review reason")
        controls.addWidget(self.reason)
        self.decide_button = QPushButton("Record explicit decision")
        self.clear_button = QPushButton("Clear selected decision")
        controls.addWidget(self.decide_button)
        controls.addWidget(self.clear_button)

        self.summary = QPlainTextEdit()
        self.summary.setReadOnly(True)
        self.summary.setAccessibleName("Review preview or active storage report")
        layout.addWidget(self.summary, 1)
        self.preview_button = QPushButton("Preview all decisions")
        self.confirmation = QCheckBox("Confirm the exact preview and save to the isolated association store")
        self.save_button = QPushButton("Save approved review")
        layout.addWidget(self.preview_button)
        layout.addWidget(self.confirmation)
        layout.addWidget(self.save_button)
        self.status = _plain_label("Ready. No inventory has been run.")
        layout.addWidget(self.status)

        self.authorization.toggled.connect(self._authorization_changed)
        self.inspect_button.clicked.connect(self.inspect_registrations)
        self.provenance_button.clicked.connect(self.provenance)
        self.registered.currentIndexChanged.connect(self._registration_selected)
        self.reconcile_reason.textChanged.connect(self._reconciliation_edited)
        self.remove_button.clicked.connect(self.preview_removal)
        self.replace_button.clicked.connect(self.preview_replacement)
        self.confirmation.toggled.connect(self._sync)
        self.files.currentRowChanged.connect(self._select)
        self.action.currentIndexChanged.connect(self._targets)
        self.target.currentIndexChanged.connect(self._sync)
        self.reason.textChanged.connect(self._sync)
        self.scan_button.clicked.connect(self.scan)
        self.reset_button.clicked.connect(self.reset_review)
        self.account_button.clicked.connect(self.account)
        self.decide_button.clicked.connect(self.decide)
        self.clear_button.clicked.connect(self.clear_decision)
        self.preview_button.clicked.connect(self.make_preview)
        self.save_button.clicked.connect(self.save)
        self._sync()

    @property
    def busy(self):
        return self._job is not None

    def _item(self):
        row = self.files.currentRow()
        if self.session is not None and 0 <= row < len(self.session.items):
            return self.session.items[row]
        return None

    def _sync(self, *_):
        ready = not self.busy and not self._closed
        active = self.session is not None and not self.session.closed
        item = self._item() if active else None
        authorized = self.authorization.isChecked()
        self.authorization.setEnabled(ready)
        self.scan_button.setEnabled(ready and not active and authorized)
        self.reset_button.setEnabled(ready and active)
        self.account_button.setEnabled(ready and not active and authorized)
        self.files.setEnabled(ready and active)
        self.action.setEnabled(ready and item is not None)
        action = self.action.currentData()
        selects = action in ("approve", "manual_approve")
        self.target.setEnabled(ready and item is not None and selects)
        self.reason.setEnabled(ready and item is not None)
        self.decide_button.setEnabled(ready and item is not None and action is not None
            and bool(self.reason.text().strip()) and (not selects or self.target.currentData() is not None))
        self.clear_button.setEnabled(ready and item is not None and item.decision is not None)
        self.preview_button.setEnabled(ready and active and self.session.pending_count == 0)
        correction = self._selected_registration()
        reason = bool(self.reconcile_reason.text().strip())
        self.inspect_button.setEnabled(ready and not active)
        self.provenance_button.setEnabled(ready and not active and authorized)
        self.registered.setEnabled(ready and bool(self._active_rows))
        self.reconcile_reason.setEnabled(ready and correction is not None)
        self.remove_button.setEnabled(ready and not active and correction is not None and reason)
        self.replace_button.setEnabled(ready and active and authorized and correction is not None
                                       and reason and self.session.pending_count == 0)
        removing = (self.preview is not None and type(self.preview.plan) is ReconciliationPlan
                    and self.preview.plan.replacement is None)
        can_save = ready and self.preview is not None and (removing or (active and authorized))
        self.confirmation.setEnabled(can_save)
        self.save_button.setEnabled(can_save and self.confirmation.isChecked())

    def _authorization_changed(self, checked):
        if not checked:
            self.confirmation.setChecked(False)
        self._sync()

    def _selected_registration(self):
        index = self.registered.currentIndex() - 1
        return self._active_rows[index] if 0 <= index < len(self._active_rows) else None

    def _reconciliation_edited(self, *_):
        if self.preview is not None and type(self.preview.plan) is ReconciliationPlan:
            self._invalidate()
        self._sync()

    def _registration_selected(self, *_):
        self._reconciliation_edited()
        selected = self._selected_registration()
        if selected is not None and not self.busy and self.preview is None:
            location, evidence = selected
            self.summary.setPlainText("\n".join((
                f"Active registration at history revision {len(self._active_history)} (historical evidence only)",
                f"{location.volume_id} / {location.relative_path}",
                _target_label(evidence.target), f"File ID: {evidence.identity[1]}",
                f"Recorded logical bytes: {evidence.size_bytes}",
                f"Modification token: {evidence.modified_token}",
                "Not proof of current availability or verification.")))
        elif selected is None and self.preview is None and not self.busy:
            self.summary.clear()
        self._sync()

    def _clear_registrations(self):
        self._active_history = None
        self._active_rows = ()
        self.registered.blockSignals(True)
        self.registered.clear()
        self.registered.addItem("Refresh active registrations first", None)
        self.registered.blockSignals(False)
        self.reconcile_reason.clear()

    def inspect_registrations(self):
        if not self.inspect_button.isEnabled():
            return False
        self._invalidate()
        self._clear_registrations()
        def work():
            history = self._store.history()
            rows = tuple((loc, AssociationEvidence.from_value(value))
                         for loc, value in sorted(_collect(history).items(),
                             key=lambda pair: (pair[0].volume_id, pair[0].relative_path)))
            return history, rows
        return self._launch("Inspect registrations", work)

    def _preview_correction(self, replacing):
        button = self.replace_button if replacing else self.remove_button
        if not button.isEnabled():
            return False
        location, previous = self._selected_registration()
        history = self._active_history
        reason = self.reconcile_reason.text()
        session = self.session if replacing else None
        self._invalidate()
        def work():
            preview = self._store.preview_reconciliation(location, reason=reason, replacement_session=session)
            if preview.previous_history != history or preview.plan.previous != previous:
                raise ValueError("Active registration changed since inspection; refresh and review again.")
            return preview
        return self._launch("Reconciliation preview", work)

    def preview_removal(self):
        return self._preview_correction(False)

    def preview_replacement(self):
        return self._preview_correction(True)

    def provenance(self):
        if not self.provenance_button.isEnabled():
            return False
        self._invalidate()
        self.last_provenance = None
        return self._launch("Verification provenance", lambda: report_archive_verification(
            self._store, view=self._view, requests=(AccountingRequest(self._scope, self._provider),),
            inventory_authorized=True))

    def _select(self, *_):
        item = self._item()
        self.action.setCurrentIndex(0)
        self.reason.clear()
        if item is None:
            self.evidence.clear()
        else:
            match = item.match
            archive = match.archive
            lines = [archive.observed_path, f"Stable volume: {archive.location.volume_id}",
                     f"Relative path: {archive.location.relative_path}", f"File ID: {archive.file_id}",
                     f"Logical bytes: {archive.size_bytes}", f"Modification token: {archive.modified_token}",
                     f"Automatic match: {match.status} (not verified)"]
            for suggestion in match.suggestions:
                lines.append(_target_label(suggestion.target))
                for ev in suggestion.evidence:
                    lines.append(f"  {ev.source}: {ev.compared_name} | {ev.comparison} | "
                                 f"region removed: {ev.region_removed or 'none'} | "
                                 f"edition unspecified: {ev.edition_unspecified}")
            if item.decision:
                d = item.decision
                lines.append(f"Decision: {d.action} — {d.reason}")
                if d.target:
                    lines.append(_target_label(d.target))
            self.evidence.setPlainText("\n".join(lines))
        self._targets()

    def _targets(self, *_):
        self.target.clear()
        self.target.addItem("Choose an exact target", None)
        item = self._item()
        if item is not None:
            action = self.action.currentData()
            choices = (tuple(s.target for s in item.match.suggestions) if action == "approve"
                       else self.session.manual_targets if action == "manual_approve" else ())
            for choice in choices:
                self.target.addItem(_target_label(choice), choice)
        self._sync()

    def _invalidate(self):
        self.preview = None
        self.confirmation.setChecked(False)
        self.summary.clear()

    def _render(self):
        selected = self.files.currentRow()
        self.files.blockSignals(True)
        self.files.clear()
        if self.session is not None:
            for item in self.session.items:
                status = item.decision.action if item.decision else "pending"
                self.files.addItem(f"{item.match.archive.observed_path} | {item.match.status} | {status}")
        self.files.blockSignals(False)
        if self.files.count():
            self.files.setCurrentRow(max(0, min(selected, self.files.count() - 1)))
        self._select()
        self._sync()

    def _launch(self, name, task):
        if self.busy or self._closed:
            return False
        self._operation = name
        self._job = _Job(task, self)
        self._job.finished.connect(self._finished)
        self.status.setText(f"{name} in progress…")
        self._sync()
        self._job.start()
        return True

    def _finished(self):
        job, name = self._job, self._operation
        self._job = self._operation = None
        if job.error is not None:
            self._invalidate()
            self.status.setText(f"{name} refused: {job.error}")
            if self.session is not None and self.session.closed:
                self.session = None
                self._render()
        elif name == "Discovery":
            self.session = job.value
            self._render()
            self.status.setText(f"Discovered {len(self.session.items)} candidates; explicit decisions required.")
        elif name == "Preview":
            self.preview = job.value
            lines = [f"Prior history revision: {self.preview.previous_revision}",
                     "Review every decision below. No file contents have been verified."]
            for d in self.preview.plan.decisions:
                lines.extend((f"{d.path}: {d.action}", f"Reason: {d.reason}"))
                if d.target:
                    lines.append(_target_label(d.target))
            self.summary.setPlainText("\n".join(lines))
            self.status.setText("Preview ready; explicit final confirmation required.")
        elif name == "Inspect registrations":
            self._active_history, self._active_rows = job.value
            self.registered.blockSignals(True)
            self.registered.clear()
            self.registered.addItem("Choose an exact registered location", None)
            for location, evidence in self._active_rows:
                self.registered.addItem(f"{location.volume_id} / {location.relative_path} | {_target_label(evidence.target)}")
            self.registered.blockSignals(False)
            self.summary.setPlainText(f"{len(self._active_rows)} active registrations at history revision "
                                      f"{len(self._active_history)}. Select a location to inspect historical evidence.")
            self.status.setText("Active registrations loaded; no archive inventory performed.")
        elif name == "Reconciliation preview":
            self.preview = job.value
            plan = self.preview.plan
            lines = [f"Prior history revision: {self.preview.previous_revision}",
                     f"Operation: {plan.action}", f"Location: {plan.location.volume_id} / {plan.location.relative_path}",
                     f"Reason: {plan.reason}", f"Previous target: {_target_label(plan.previous.target)}",
                     f"Previous file ID: {plan.previous.identity[1]}",
                     f"Previous logical bytes: {plan.previous.size_bytes}",
                     f"Previous modification token: {plan.previous.modified_token}"]
            if plan.replacement is None:
                lines.append("Unregister association only. No archive access or file deletion.")
            else:
                for decision in plan.replacement.decisions:
                    lines.extend((f"{decision.path}: {decision.action}", f"Reason: {decision.reason}"))
                    if decision.target:
                        row = next(m.archive for m in plan.replacement.report.matches
                                   if m.archive.observed_path == decision.path)
                        lines.extend((f"New target: {_target_label(decision.target)}",
                                      f"New file ID: {row.file_id}", f"New logical bytes: {row.size_bytes}",
                                      f"New modification token: {row.modified_token}"))
                lines.append("Fresh inventory and catalog required on save; no content verification.")
            self.summary.setPlainText("\n".join(lines))
            self.status.setText("Reconciliation preview ready; explicit final confirmation required.")
        elif name in ("Save", "Reconcile"):
            self.last_result = job.value
            self.session = None
            self._invalidate()
            self._clear_registrations()
            self.last_accounting = self.last_provenance = None
            self._render()
            saved = self.last_result.saved
            self.status.setText(f"Saved review revision {saved.revision}; backup: {self.last_result.backup_path}"
                                if saved else "Empty review; no write or backup.")
        elif name == "Verification provenance":
            self.last_provenance = job.value
            report = self.last_provenance
            lines = ["Historical verification only — no current content verification.",
                     f"Active history revision: {report.accounting.history_revision}",
                     f"Digital records available: {report.records_available}",
                     f"Digital events available: {report.events_available}"]
            def describe(check):
                return (f"{check.kind} | path: {check.file_path} | bytes: {check.size_bytes} | "
                        f"SHA-256: {check.sha256} | historical expected-hash flag: {check.hash_matched}")
            for location in report.locations:
                archive = location.archive
                lines.extend(("", f"{archive.location.volume_id} / {archive.location.relative_path}",
                              _target_label(archive.target), f"Observed status: {archive.status}"))
                for version in location.versions:
                    lines.extend((f"Version: {version.version_id} | exists: {version.version_exists}",
                                  f"History consistency: {version.consistency}",
                                  f"Association evidence: {version.association}"))
                    if version.record is None:
                        lines.append("No historical record")
                    else:
                        lines.extend((describe(version.record.check),
                                      f"Verified at: {version.record.verified_at} | Archived at: {version.record.archived_at}"))
                    for event in version.events:
                        lines.append(f"Event {event.event_id} at {event.recorded_at}: {describe(event.check)}")
            self.summary.setPlainText("\n".join(lines))
            self.status.setText("Historical verification report loaded; no content verified.")
        elif name == "Accounting":
            self.last_accounting = job.value
            r = self.last_accounting
            lines = [f"Active registration history revision: {r.history_revision}",
                     f"Registered logical bytes (active historical evidence): {r.historical_logical_bytes}",
                     f"Observed unique logical bytes: {r.observed_logical_bytes}",
                     f"Observed unique files: {r.observed_unique_files}",
                     f"All registered locations observed: {r.all_registered_locations_observed}",
                     "Logical lengths are not allocated disk space. No current content verification."]
            lines.extend(f"{row.location.volume_id} / {row.location.relative_path}: {row.status}"
                         for row in r.locations)
            self.summary.setPlainText("\n".join(lines))
            self.status.setText("Accounting refreshed." if r.complete else "Accounting incomplete; see evidence.")
        job.deleteLater()
        self._sync()

    def scan(self):
        if not self.scan_button.isEnabled():
            return False
        self.session = None
        self._invalidate()
        self._render()
        def work():
            inventory = self._store._refresh(self._view, self._scope, self._provider)
            if not inventory.reviewable:
                raise ValueError("Incomplete inventory: " + "; ".join(f"{i.path}: {i.reason}" for i in inventory.issues))
            return ArchiveReviewSession(inventory, self._store._catalog(), platform=self._platform)
        return self._launch("Discovery", work)

    def decide(self):
        if not self.decide_button.isEnabled():
            return False
        item = self._item()
        path, action, reason = item.match.archive.observed_path, self.action.currentData(), self.reason.text()
        try:
            if action in ("approve", "manual_approve"):
                # Qt may copy Python values placed into QVariant. Resolve the
                # exact issued object by stable value from the current choices.
                value = self.target.currentData()
                choices = (tuple(s.target for s in item.match.suggestions) if action == "approve"
                           else self.session.manual_targets)
                target = next(t for t in choices if t == value)
                method = self.session.approve if action == "approve" else self.session.approve_manual
                method(path, target, reason=reason, confirmed=True)
            else:
                method = self.session.skip if action == "skip" else self.session.defer
                method(path, reason=reason)
        except (ValueError, PermissionError, StopIteration) as exc:
            self.status.setText(f"Decision refused: {exc}")
            return False
        self._invalidate()
        self._render()
        self.status.setText(f"Decision recorded in memory; {self.session.pending_count} pending.")
        return True

    def clear_decision(self):
        if not self.clear_button.isEnabled():
            return False
        self.session.clear(self._item().match.archive.observed_path)
        self._invalidate()
        self._render()
        self.status.setText("Decision cleared.")
        return True

    def reset_review(self):
        if not self.reset_button.isEnabled():
            return False
        if QMessageBox.question(self, "Discard review", "Discard all unsaved decisions?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return False
        self.session = None
        self._invalidate()
        self._render()
        self.status.setText("Unsaved review discarded.")
        return True

    def make_preview(self):
        if not self.preview_button.isEnabled():
            return False
        self._invalidate()
        session = self.session
        return self._launch("Preview", lambda: self._store.preview(session))

    def save(self):
        if not self.save_button.isEnabled():
            return False
        preview = self.preview
        if type(preview.plan) is ReconciliationPlan:
            if preview.plan.replacement is None:
                return self._launch("Reconcile", lambda: self._store.confirm_reconciliation(preview, confirmed=True))
            return self._launch("Reconcile", lambda: self._store.confirm_reconciliation(preview,
                view=self._view, provider=self._provider, inventory_authorized=True, confirmed=True))
        return self._launch("Save", lambda: self._store.confirm(preview, view=self._view,
            provider=self._provider, inventory_authorized=True, confirmed=True))

    def account(self):
        if not self.account_button.isEnabled():
            return False
        self._invalidate()
        self.last_accounting = None
        return self._launch("Accounting", lambda: account_archive_storage(self._store,
            view=self._view, requests=(AccountingRequest(self._scope, self._provider),),
            inventory_authorized=True))

    def closeEvent(self, event):
        if self.busy:
            self.status.setText("Operation running; close after it finishes.")
            event.ignore()
            return
        if not self._closed:
            self._store.close()
            self._closed = True
            self.session = self.preview = None
        super().closeEvent(event)
