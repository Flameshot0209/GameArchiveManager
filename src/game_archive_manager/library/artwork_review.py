"""Explicit local-image review within isolated temporary or durable fixture sessions.

A fixed copy of read-only library records is displayed in a separate grid.
No original library, artwork source, archive, or production cache is written.
"""
from __future__ import annotations

from copy import deepcopy
import os
from pathlib import Path
import stat

from PySide6.QtCore import Qt, QSize
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox,
    QPlainTextEdit, QPushButton, QSplitter, QVBoxLayout, QWidget, QDialog, QDialogButtonBox, QListWidget, QListWidgetItem, QAbstractItemView,
)

from .grid_view import MasterLibraryGrid
from .local_artwork_cache import DisposableArtworkCache, _MAX_BYTES, _versions
from .persistent_artwork_cache import PersistentArtworkCache


def read_selected_cover(filename):
    """Read only the selected regular image file, with a bounded byte count."""
    path = Path(filename)
    if path.suffix.lower() not in (".png", ".jpg", ".jpeg"):
        raise ValueError("Select a PNG or JPEG file.")
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise ValueError("Select an existing regular image file.")
    before = path.stat()
    if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= _MAX_BYTES:
        raise ValueError("Selected image is empty or exceeds the byte limit.")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (
            before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns
        ):
            raise ValueError("Selected image changed before reading.")
        raw = stream.read(_MAX_BYTES + 1)
        after = os.fstat(stream.fileno())
    if (len(raw) != opened.st_size or len(raw) > _MAX_BYTES
            or after.st_size != opened.st_size or after.st_mtime_ns != opened.st_mtime_ns):
        raise ValueError("Selected image changed while reading.")
    return raw, path.name


class _ArtworkReviewPanel(QWidget):
    """Shared review interaction, with a separately defined storage lifecycle."""

    _persistent = False
    _production = False

    def __init__(self, games, *, cache_factory, on_closed=None, on_covers_changed=None,
                 initial_covers=None, owns_cache=True):
        super().__init__()
        self.setObjectName("persistentArtworkReview" if self._persistent else "disposableArtworkReview")
        self.setWindowTitle("Artwork" if self._production else "Development Persistent Front-Cover Artwork Review" if self._persistent
                            else "Temporary Front-Cover Artwork Review")
        self.resize(1250, 780)
        self._games = deepcopy(list(games))
        versions = _versions(self._games)
        self._on_closed = on_closed
        self._on_covers_changed = on_covers_changed
        self._closed = False
        self.review = None
        self.cache = cache_factory()
        self._owns_cache = owns_cache
        try:
            root = QVBoxLayout(self)
            if self._production:
                notice_text = "Missing front covers are retrieved from permitted providers. You can also review and replace a cover from a local image."
            elif self._persistent:
                notice_text = ("DEVELOPMENT FIXTURE ARTWORK — fixed read-only library snapshot. "
                               "Confirmed assignments persist in this isolated sidecar after closing. "
                               "A validated backup precedes each new revision. No production writes "
                               "or online retrieval.\n"
                               f"Store: {self.cache.store.path}\n"
                               f"Library namespace: {self.cache.store.library_namespace}")
            else:
                notice_text = ("TEMPORARY ARTWORK SESSION — fixed read-only library snapshot. "
                               "Only this session's cache changes. Closing discards all assignments "
                               "and images. No save-back or online retrieval.")
            if getattr(self.cache, "_owned", None) is not None:
                notice_text = ("SCOPED TEMPORARY ARTWORK — generated library snapshot only. "
                               "The cache is on the selected runtime drive. Closing removes only the "
                               "exact owned cache if safe; unexpected contents are retained for review. "
                               "No save-back or online retrieval.\nCache: " + str(self.cache._path))
            notice = QLabel(notice_text)
            notice.setObjectName("artworkSessionNotice")
            notice.setTextFormat(Qt.TextFormat.PlainText)
            notice.setWordWrap(True)
            root.addWidget(notice)
            split = QSplitter(Qt.Orientation.Horizontal)
            root.addWidget(split, 1)
            controls = QWidget()
            panel = QVBoxLayout(controls)
            self.version_search = QLineEdit()
            self.version_search.setPlaceholderText("Find a game or edition...")
            self.version_search.setClearButtonEnabled(True)
            self.console_filter = QComboBox()
            self.console_filter.setAccessibleName("Filter artwork by console")
            self.console_filter.addItem("All consoles", "")
            for platform in sorted({v.platform for v in versions.values()}, key=str.casefold):
                self.console_filter.addItem(platform, platform)
            filter_row = QHBoxLayout()
            filter_row.addWidget(self.version_search, 1)
            filter_row.addWidget(self.console_filter)
            panel.addLayout(filter_row)
            self.version = QComboBox()
            self.version.setObjectName("artworkVersion")
            self.version.setAccessibleName("Exact console version")
            self.version.addItem("Choose a console version", None)
            self._version_records = tuple(sorted(versions.values(),
                key=lambda v: (v.title.casefold(), v.platform.casefold(), v.edition.casefold(), v.version_id)))
            for version in self._version_records:
                self.version.addItem(self._version_label(version), version.version_id)
            panel.addWidget(self.version)
            self.choose_button = QPushButton("Choose and Review Image...")
            self.choose_button.setObjectName("chooseFrontCoverImage")
            panel.addWidget(self.choose_button)
            self.image = QLabel("No proposed image")
            self.image.setObjectName("proposedFrontCover")
            self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.image.setMinimumHeight(150)
            panel.addWidget(self.image)
            self.details = QPlainTextEdit()
            self.details.setObjectName("frontCoverReviewDetails")
            self.details.setReadOnly(True)
            self.details.setMinimumHeight(100)
            panel.addWidget(self.details, 1)
            self.front = QCheckBox("This is the correct front cover for the selected version.")
            self.front.setObjectName("confirmFrontCoverIdentity")
            self.rights = QCheckBox("I have permission to use this image.")
            self.rights.setObjectName("confirmFrontCoverRights")
            panel.addWidget(self.front)
            panel.addWidget(self.rights)
            self.assign_button = QPushButton("Confirm Persistent Assignment..." if self._persistent
                                             else "Confirm Temporary Assignment...")
            self.assign_button.setObjectName("confirmArtworkAssignment")
            panel.addWidget(self.assign_button)
            self.history = QPlainTextEdit()
            self.history.setObjectName("artworkAssignmentHistory")
            self.history.setReadOnly(True)
            self.history.setMinimumHeight(80)
            panel.addWidget(self.history, 1)
            self.refresh_button = QPushButton("Reload Cached Covers")
            self.refresh_button.setObjectName("reloadArtworkCache")
            panel.addWidget(self.refresh_button)
            self.status = QLabel("")
            self.status.setTextFormat(Qt.TextFormat.PlainText)
            self.status.setWordWrap(True)
            panel.addWidget(self.status)
            self.controls_layout = panel
            self.close_button = QPushButton("Close (Keep Saved Assignments)" if self._persistent
                                            else "Close and Discard Session")
            self.close_button.clicked.connect(self.close)
            panel.addWidget(self.close_button)
            split.addWidget(controls)
            self.grid = MasterLibraryGrid()
            # Select the initial cover mode before inserting the populated
            # model so opening does not perform a second full tree layout.
            self.grid.cover_toggle.setChecked(True)
            self.grid.set_library(self._games, front_covers=initial_covers)
            split.addWidget(self.grid)
            split.setSizes([460, 790])
            self.version.currentIndexChanged.connect(self._selection_changed)
            self.version_search.textChanged.connect(self._filter_versions)
            self.console_filter.currentIndexChanged.connect(self._filter_versions)
            self.choose_button.clicked.connect(self.choose_image)
            self.front.toggled.connect(self._update_buttons)
            self.rights.toggled.connect(self._update_buttons)
            self.assign_button.clicked.connect(self.confirm_assignment)
            self.refresh_button.clicked.connect(self.refresh_covers)
            self._selection_changed()
            if self._persistent:
                if initial_covers is None:
                    self.refresh_covers()
                else:
                    self.status.setText(f"{len(initial_covers)} covers from the current library view. Reload Cached Covers checks the saved images.")
        except Exception:
            if self._owns_cache:
                self.cache.close()
            raise

    @staticmethod
    def _version_label(version):
        return f"{version.title} — {version.platform} — {version.edition or '(unspecified edition)'} [{version.version_id}]"

    def _filter_versions(self, *_):
        selected = self.version.currentData()
        query = " ".join(self.version_search.text().casefold().split())
        platform = self.console_filter.currentData()
        self.version.blockSignals(True)
        self.version.clear()
        self.version.addItem("Choose a console version", None)
        for v in self._version_records:
            if (not platform or v.platform == platform) and all(
                    word in self._version_label(v).casefold() for word in query.split()):
                self.version.addItem(self._version_label(v), v.version_id)
        index = self.version.findData(selected)
        self.version.setCurrentIndex(index if index > 0 else (1 if self.version.count() == 2 else 0))
        self.version.blockSignals(False)
        if selected != self.version.currentData():
            self._selection_changed()

    def set_games(self, games, *, loaded=None):
        """Refresh exact versions without losing the active search/filter."""
        self._invalidate()
        self._games = deepcopy(list(games))
        versions = _versions(self._games)
        self._version_records = tuple(sorted(versions.values(),
            key=lambda v: (v.title.casefold(), v.platform.casefold(), v.edition.casefold(), v.version_id)))
        platform = self.console_filter.currentData()
        self.console_filter.blockSignals(True)
        self.console_filter.clear()
        self.console_filter.addItem("All consoles", "")
        for name in sorted({v.platform for v in versions.values()}, key=str.casefold):
            self.console_filter.addItem(name, name)
        self.console_filter.setCurrentIndex(max(0, self.console_filter.findData(platform)))
        self.console_filter.blockSignals(False)
        self.grid.replace_preserving_view(self._games)
        self._filter_versions()
        self._selection_changed()
        return self.refresh_covers(loaded=loaded)

    def replace_game_record(self,gid,record,images):
        prior=next((g for g in self._games if g.get("id")==gid),None)
        self._games=[g for g in self._games if g.get("id")!=gid]
        if record is not None:
            self._games.append(deepcopy(record))
        self.grid.replace_game(gid,record,front_covers=images)
        old_versions=_versions([prior] if prior else [])
        new_versions=_versions([record] if record else [])
        if old_versions==new_versions:
            return
        selected=self.version.currentData()
        self._version_records=tuple(sorted(
            (*[v for v in self._version_records if v.version_id not in old_versions],*new_versions.values()),
            key=lambda v:(v.title.casefold(),v.platform.casefold(),v.edition.casefold(),v.version_id)))
        if {v.platform for v in old_versions.values()}!={v.platform for v in new_versions.values()}:
            platform=self.console_filter.currentData()
            self.console_filter.blockSignals(True)
            self.console_filter.clear()
            self.console_filter.addItem("All consoles","")
            for name in sorted({v.platform for v in self._version_records},key=str.casefold):
                self.console_filter.addItem(name,name)
            self.console_filter.setCurrentIndex(max(0,self.console_filter.findData(platform)))
            self.console_filter.blockSignals(False)
        self._filter_versions()
        if selected in old_versions and old_versions.get(selected)!=new_versions.get(selected):
            self._selection_changed()

    def _update_buttons(self, *_):
        self.choose_button.setEnabled(not self._closed and self.version.currentData() is not None)
        self.assign_button.setEnabled(not self._closed and self.review is not None
                                      and self.front.isChecked() and self.rights.isChecked())

    def _invalidate(self):
        self.review = None
        self.front.setChecked(False)
        self.rights.setChecked(False)
        self.image.clear()
        self.image.setText("No proposed image")
        self.details.clear()
        self._update_buttons()

    def _selection_changed(self, *_):
        self._invalidate()
        self.status.clear()
        self._show_history()

    def _show_history(self):
        vid = self.version.currentData()
        try:
            rows = self.cache.history(vid) if vid and not self._closed else ()
            self.history.setPlainText("\n\n".join(
                f"Revision {row.revision} — {row.source_label}\n"
                f"{row.version.title} / {row.version.platform} / {row.version.edition or '(unspecified edition)'}\n"
                f"Image SHA-256: {row.image_sha256}\n{row.recorded_at}" for row in rows
            ) or "No assignments for selected version.")
        except Exception as exc:
            self.history.setPlainText(f"History unavailable: {exc}")

    def choose_image(self):
        if self._closed or self.version.currentData() is None:
            return False
        vid = self.version.currentData()
        self._invalidate()
        filename, _ = QFileDialog.getOpenFileName(self, "Choose local front-cover image", "",
                                                  "PNG and JPEG images (*.png *.jpg *.jpeg)")
        if self._closed or self.version.currentData() != vid or not filename:
            return False
        try:
            raw, label = read_selected_cover(filename)
            plan = self.cache.preview_assignment(self._games, vid, raw, source_label=label)
            image = self.cache.preview_image(plan)
            if image.isNull():
                raise ValueError("Proposed cover could not be displayed.")
        except Exception as exc:
            self.status.setText(f"Review unavailable: {exc}")
            return False
        self.review = plan
        self.image.setPixmap(image.scaled(QSize(150, 220), Qt.AspectRatioMode.KeepAspectRatio,
                                          Qt.TransformationMode.SmoothTransformation))
        self.details.setPlainText(plan.as_text())
        self.status.setText("Review the image and exact version before confirming.")
        self._update_buttons()
        return True

    def confirm_assignment(self):
        if self._closed or not self.assign_button.isEnabled():
            return False
        plan = self.review
        if plan is None or self.version.currentData() != plan.version.version_id:
            return False
        title = ("Confirm front-cover assignment" if self._production else "Confirm persistent development front-cover assignment" if self._persistent
                 else "Confirm temporary front-cover assignment")
        prompt = ("Save the reviewed image in the application artwork library?" if self._production else "Store the reviewed image in this isolated durable development sidecar? "
                  "It will remain after closing." if self._persistent
                  else "Store only the reviewed image in this temporary cache?")
        answer = QMessageBox.question(
            self, title, plan.as_text() + "\n\n" + prompt,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if (answer != QMessageBox.StandardButton.Yes or self._closed or self.review is not plan
                or self.version.currentData() != plan.version.version_id
                or not self.front.isChecked() or not self.rights.isChecked()):
            return False
        try:
            result = self.cache.assign(self._games, plan, confirmed=True,
                                       front_cover_confirmed=True, rights_confirmed=True)
        except Exception as exc:
            self._invalidate()
            self.status.setText(f"Assignment refused: {exc}")
            return False
        self._invalidate()
        self._show_history()
        # A cache commit and a display refresh are separate outcomes.
        if self.refresh_covers():
            scope = "Library" if self._production else "Persistent development" if self._persistent else "Temporary"
            self.status.setText(f"{scope} assignment recorded (revision {result.revision}). "
                                + self.status.text())
        else:
            self.status.setText("Assignment committed; " + self.status.text())
        return True

    def refresh_covers(self, *, loaded=None):
        if self._closed:
            return False
        try:
            if loaded is None:
                loaded = self.cache.load(self._games)
            self.grid.set_front_covers(loaded.images)
            if callable(self._on_covers_changed):
                self._on_covers_changed(loaded.images)
        except Exception as exc:
            self.grid.set_front_covers(None)
            if callable(self._on_covers_changed):
                self._on_covers_changed(None)
            self.status.setText(f"Cached covers unavailable: {exc}")
            return False
        self.status.setText(f"{len(loaded.images)} version covers loaded. "
                            + ("; ".join(loaded.issues) if loaded.issues else "No cache warnings."))
        return True

    def closeEvent(self, event):
        if not self._closed:
            self._closed = True
            self._invalidate()
            self.grid.set_front_covers(None)
            try:
                if self._owns_cache:
                    self.cache.close()
            finally:
                if self._on_closed:
                    self._on_closed(self)
        super().closeEvent(event)


class DisposableArtworkReviewPanel(_ArtworkReviewPanel):
    """Existing temporary review; closing still discards the entire cache."""

    def __init__(self, games, *, on_closed=None, runtime_run=None, development_mode=False):
        super().__init__(games, cache_factory=(DisposableArtworkCache if runtime_run is None else
            lambda: DisposableArtworkCache(runtime_run=runtime_run, development_mode=development_mode)),
            on_closed=on_closed)


class PersistentArtworkReviewPanel(_ArtworkReviewPanel):
    """Explicitly reopen an existing development fixture sidecar for review.

    This is not connected to normal library startup. The caller must supply the
    exact previously created store handle and namespace and opt in to development.
    Closing the panel closes its handle but retains confirmed assignments.
    """

    _persistent = True

    def __init__(self, games, *, store=None, library_namespace=None, development_mode=False, on_closed=None,
                 cache_factory=None, on_covers_changed=None, initial_covers=None, owns_cache=True):
        super().__init__(
            games,
            cache_factory=cache_factory or (lambda: PersistentArtworkCache.open(
                store, library_namespace, development_mode=development_mode)),
            on_closed=on_closed, on_covers_changed=on_covers_changed,
            initial_covers=initial_covers, owns_cache=owns_cache,
        )


class ApplicationArtworkReviewPanel(PersistentArtworkReviewPanel):
    """Actual application-owned artwork and background retrieval controls."""
    _production = True

    def __init__(self, games, *, session, **kwargs):
        self.session = session
        super().__init__(games, **kwargs)
        row = QHBoxLayout()
        self.retrieve_selected = QPushButton("Retrieve This Game")
        self.retrieve_multiple = QPushButton("Select Games...")
        self.retrieve_filtered = QPushButton("Retrieve Filtered")
        self.retrieve_all = QPushButton("Retrieve All Missing")
        for button in (self.retrieve_selected,self.retrieve_multiple,self.retrieve_filtered,self.retrieve_all):
            row.addWidget(button)
            button.setEnabled(session.artwork_enabled)
        self.controls_layout.insertLayout(3, row)
        self.queue_status = QLabel("")
        self.queue_status.setWordWrap(True)
        self.queue_status.setTextFormat(Qt.TextFormat.PlainText)
        self.controls_layout.insertWidget(4, self.queue_status)
        self.pause_retrieval = QPushButton("Pause Online Retrieval")
        self.pause_retrieval.setCheckable(True)
        self.pause_retrieval.setChecked("artwork" in session.artwork_pipeline.paused_stages())
        self.pause_retrieval.setText("Resume Online Retrieval" if self.pause_retrieval.isChecked() else "Pause Online Retrieval")
        self.pause_retrieval.setEnabled(session.artwork_enabled)
        self.pause_retrieval.toggled.connect(self._pause)
        self.controls_layout.insertWidget(5, self.pause_retrieval)
        self.retrieval_report = QPushButton("Retrieval Report...")
        self.retrieval_report.clicked.connect(self._open_retrieval_report)
        self.controls_layout.insertWidget(6, self.retrieval_report)
        self.retrieve_selected.clicked.connect(lambda: self._queue([self.version.currentData()]))
        self.retrieve_multiple.clicked.connect(self._select_multiple)
        self.retrieve_filtered.clicked.connect(lambda: self._queue(
            [self.version.itemData(i) for i in range(1,self.version.count())]))
        self.retrieve_all.clicked.connect(lambda: self._queue(
            [v.version_id for v in self._version_records]))
        self.assign_button.setText("Confirm Cover Assignment...")
        self.close_button.setText("Close Artwork")
        self.update_queue_status(session.artwork_pipeline.jobs())

    @staticmethod
    def _version_label(version):
        return " - ".join(filter(None, (version.title, version.platform, version.edition)))

    def _pause(self, paused):
        try:
            self.session.artwork_pipeline.set_stage_paused("artwork", paused)
            self.pause_retrieval.setText("Resume Online Retrieval" if paused else "Pause Online Retrieval")
            if not paused:
                self.session.queue_artwork(())
        except (OSError, ValueError, RuntimeError) as exc:
            self.status.setText(f"Could not change artwork queue: {exc}")

    def _select_multiple(self):
        dialog = QDialog(self)
        dialog.setWindowTitle("Select games for artwork retrieval")
        dialog.resize(580, 440)
        layout = QVBoxLayout(dialog)
        listing = QListWidget()
        listing.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        for i in range(1, self.version.count()):
            item = QListWidgetItem(self.version.itemText(i))
            item.setData(Qt.ItemDataRole.UserRole, self.version.itemData(i))
            listing.addItem(item)
        layout.addWidget(listing)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok |
                                   QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self._queue([item.data(Qt.ItemDataRole.UserRole) for item in listing.selectedItems()])

    def _queue(self, ids):
        try:
            # The admitted display already contains verified covers. The
            # worker independently verifies any existing assignment before write.
            changed = self.session.queue_artwork(
                [vid for vid in ids if vid and not self.grid._front_covers.has_cover(vid)],
                retry_failed=True)
            self.update_queue_status(self.session.artwork_pipeline.jobs())
            self.status.setText(f"{changed} new or retried artwork requests. Existing covers are retained.")
            return changed
        except (OSError, ValueError, RuntimeError) as exc:
            self.status.setText(f"Artwork request unavailable: {exc}")

    def _report_snapshot(self):
        from .artwork_report import report_rows
        return report_rows(self._version_records, self.session.artwork_pipeline.jobs(),
                           self.session.pipeline.jobs(), self.grid._front_covers.has_cover)

    def _retry_report(self, ids):
        # Recheck the current durable state, current identities and cache display
        # even if the report sat open while a worker completed.
        retryable = {row.version_id for row in self._report_snapshot() if row.retryable}
        return self._queue([vid for vid in ids if vid in retryable])

    def _open_retrieval_report(self):
        from .artwork_report import ArtworkReportDialog
        ArtworkReportDialog(self, self._report_snapshot, self._retry_report).exec()

    def update_queue_status(self, jobs):
        if not self.session.artwork_enabled or self.session.profile_restart_required:
            self.queue_status.setText("Online providers unavailable; local cover assignment remains available.")
            return
        from .artwork_removal_recovery import CANCELLATION
        cancelled = sum(job.state=="failed" and job.error==CANCELLATION for job in jobs)
        counts = {state:sum(job.state == state for job in jobs)
                  for state in ("pending","running","complete","failed")}
        counts["failed"] -= cancelled
        cancelled_label = f" | {cancelled} cancelled" if cancelled else ""
        selected = next((job for job in jobs if job.version_id == self.version.currentData()), None)
        detail = (" - " + selected.error) if selected and selected.error else ""
        self.queue_status.setText(
            f"{counts['pending']} queued | {counts['running']} retrieving | "
            f"{counts['complete']} complete | {counts['failed']} need retry or review" + cancelled_label + detail)
