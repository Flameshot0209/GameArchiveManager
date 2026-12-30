"""Explicit generated spreadsheet preview workspace; never an import writer."""
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import os
from pathlib import Path
import sqlite3
import stat
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QPushButton, QVBoxLayout

from ..core.runtime_owned_directory import RuntimeOwnedDirectory
from .generated_library_placement import GeneratedLibraryPlacement
from .grid_adapter import LibraryGridAdapter
from .import_mapping import prepare_import
from .import_review_view import ImportReviewPanel
from .persistent_drive_registry import _ordinary_path
from .pre_import_backup import PreImportBackup
from .title_aliases import alias_snapshot

_LIMIT = 16 * 1024 * 1024
_EXPANDED_LIMIT = 64 * 1024 * 1024
_MAX_SOURCES = 8
_SNAPSHOT = "review-library.sqlite3"


def _read_exact(path, identity=None):
    """Bounded read of the original ordinary single-link file, not a path lease."""
    _ordinary_path(path)
    before = path.lstat()
    exact = (before.st_dev, before.st_ino)
    if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or
            not 0 < before.st_size <= _LIMIT or (identity is not None and identity != exact)):
        raise ValueError("Review file identity or bounded size changed.")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != (
                before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns):
            raise ValueError("Review file changed before read.")
        raw = stream.read(_LIMIT + 1)
        after = os.fstat(stream.fileno())
    _ordinary_path(path)
    final = path.lstat()
    if len(raw) != before.st_size or any(
            (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_nlink) !=
            (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, 1)
            for item in (after, final)):
        raise ValueError("Review file changed during read.")
    return raw, exact, sha256(raw).hexdigest()


class GeneratedImportReviewStorage:
    """Only generated database snapshot and explicit read-only source copies."""

    def __init__(self, placement, *, confirmed=False, development_mode=False):
        if confirmed is not True or development_mode is not True:
            raise PermissionError("Explicit generated review allocation required.")
        if type(placement) is not GeneratedLibraryPlacement:
            raise ValueError("Exact generated library placement required.")
        with placement.admission("indexing", confirmed=confirmed):
            self._initialize(placement)

    def _initialize(self, placement):
        self.placement = placement
        self.source = placement.require_library()
        self.owned = RuntimeOwnedDirectory.create(placement.run, "gam-import-review-",
                                                  confirmed=True, development_mode=True)
        self._files = {}
        self._closed = False
        self.retained_directory = None
        self.plan = None
        self._external = None
        self._active_stage = None
        self._plan_snapshot = None
        try:
            self.snapshot, identity = self.owned.create_file(_SNAPSHOT)
            with closing(sqlite3.connect(self.source.as_uri() + "?mode=ro", uri=True)) as src:
                src.execute("PRAGMA query_only=ON")
                self.owned.checked_file(_SNAPSHOT, identity)
                with closing(sqlite3.connect(self.snapshot.as_uri() + "?mode=rw", uri=True)) as dest:
                    src.backup(dest)
            self.placement.require_library()
            self.owned.checked_file(_SNAPSHOT, identity)
            PreImportBackup._validate(self.snapshot)
            self._files[_SNAPSHOT] = (identity, _read_exact(self.snapshot, identity)[2])
            self.checked_workspace()
        except BaseException:
            self.retained_directory = self.owned.path
            print(f"Retained incomplete generated import review: {self.retained_directory}", flush=True)
            raise

    def checked_workspace(self):
        if self._closed:
            raise ValueError("Generated import review is closed.")
        self.placement.require_library()
        directory = self.owned.checked_directory()
        if set(directory.iterdir()) != {directory / n for n in self._files}:
            raise ValueError("Unfamiliar generated import review evidence.")
        for name, (identity, digest) in self._files.items():
            if _read_exact(self.owned.checked_file(name, identity), identity)[2] != digest:
                raise ValueError("Original generated import review bytes changed.")
        return self.snapshot

    def prepare(self, path, *, platform_fallback=None):
        with self.placement.admission("indexing"):
            return self._prepare(path, platform_fallback=platform_fallback)

    def _prepare(self, path, *, platform_fallback=None):
        target = self.checked_workspace()
        path = Path(path).expanduser().absolute()
        if path.suffix.lower() not in {".csv", ".xlsx"}:
            raise ValueError("Explicit CSV or XLSX source required.")
        # The selected original is never opened writable or adopted as a DB.
        raw, external_id, digest = _read_exact(path)
        if len(self._files) >= 1 + _MAX_SOURCES:
            raise ValueError("Generated review source limit reached; close and reopen the review.")
        name = f"review-source-{uuid4().hex}{path.suffix.lower()}"
        staged, identity = self.owned.create_file(name)
        with staged.open("rb+") as handle:
            info = os.fstat(handle.fileno())
            if (info.st_dev, info.st_ino) != identity or info.st_nlink != 1:
                raise ValueError("Original review source stage changed.")
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        self._files[name] = (identity, digest)
        self.checked_workspace()
        if path.suffix.lower() == ".xlsx":
            try:
                with ZipFile(staged) as archive:
                    if (len(archive.infolist()) > 4096 or
                            sum(entry.file_size for entry in archive.infolist()) > _EXPANDED_LIMIT):
                        raise ValueError("Generated review workbook exceeds expansion limit.")
            except BadZipFile as exc:
                raise ValueError("Invalid selected Excel workbook.") from exc
        versions = [{"game_id": game["id"], "title": game["title"], "platform": v["platform"]}
                    for game in LibraryGridAdapter(target).load() for v in game["versions"]]
        self.checked_workspace()
        with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            aliases = alias_snapshot(db)
        self.checked_workspace()
        plan = prepare_import(staged, platform_fallback=platform_fallback,
                              existing_versions=versions, existing_aliases=aliases)
        self.checked_workspace()
        if plan.source_sha256 != digest or _read_exact(path, external_id)[2] != digest:
            raise ValueError("Selected spreadsheet changed during review.")
        self.plan = replace(plan, source_file=str(path))
        self._external = (path, external_id, digest)
        self._active_stage = name
        self._plan_snapshot = deepcopy(self.plan)
        return self.plan

    def checked_plan(self, plan):
        self.checked_workspace()
        if (plan is None or plan is not self.plan or plan != self._plan_snapshot
                or self._external is None):
            raise ValueError("Exact current scoped review plan required.")
        path, identity, digest = self._external
        if _read_exact(path, identity)[2] != digest:
            raise ValueError("Selected spreadsheet bytes changed; reload review.")
        return plan

    def checked_stage(self, plan):
        self.checked_plan(plan)
        identity, _ = self._files[self._active_stage]
        return self.owned.checked_file(self._active_stage, identity)

    def cleanup(self):
        if self._closed:
            return
        try:
            self.checked_workspace()
            for name, (identity, _) in tuple(self._files.items()):
                self.checked_workspace()
                self.owned.checked_file(name, identity).unlink()
                del self._files[name]
            self.owned.checked_directory().rmdir()
        except (OSError, ValueError):
            self.retained_directory = self.owned.path
            print(f"Retained generated import review evidence: {self.retained_directory}", flush=True)
        finally:
            self._closed = True


class ScopedImportPreviewPanel(ImportReviewPanel):
    """Use the preview-only panel, not the executable import bridge."""

    def __init__(self, storage, parent=None):
        if type(storage) is not GeneratedImportReviewStorage:
            raise ValueError("Exact scoped import review storage required.")
        self.storage = storage
        super().__init__(parent)
        self.safety.setText("SCOPED PREVIEW ONLY — decisions are temporary; database import is unavailable.")

    def load_file(self, path, *, platform_fallback=None):
        self.set_plan(self.storage.prepare(path, platform_fallback=platform_fallback))

    def set_plan(self, plan):
        super().set_plan(self.storage.checked_plan(plan))

    def _live_plan(self):
        if self.session is None:
            return False
        try:
            self.storage.checked_plan(self.session.plan)
            return True
        except (ValueError, OSError) as exc:
            self.details.setPlainText(f"Review unavailable: {exc}")
            for action in (self.approve_button, self.skip_button, self.reset_button, self.summary_button):
                action.setEnabled(False)
            return False

    def _refresh_selection(self):
        if self.session is None or self._live_plan():
            super()._refresh_selection()

    def approve_selected(self):
        if self._live_plan():
            super().approve_selected()

    def skip_selected(self):
        if self._live_plan():
            super().skip_selected()

    def reset_selected(self):
        if self._live_plan():
            super().reset_selected()

    def show_summary(self):
        if self._live_plan():
            super().show_summary()


class ScopedImportReviewDialog(QDialog):
    def __init__(self, placement, parent=None, *, on_saved=None, validate_current=None):
        super().__init__(parent)
        self.storage = GeneratedImportReviewStorage(placement, confirmed=True, development_mode=True)
        self._execution_dialog = None
        self.on_saved = on_saved
        self.validate_current = validate_current
        self.retained_executions = []
        try:
            self.setWindowTitle("Game Archive Manager — Generated Spreadsheet Preview")
            self.resize(1120, 760)
            self.review = ScopedImportPreviewPanel(self.storage, self)
            layout = QVBoxLayout(self)
            layout.addWidget(self.review)
            self.execution_button = QPushButton("Review & Import..." if callable(on_saved) else "Open Disposable Import Sandbox...")
            self.execution_button.clicked.connect(self.open_execution)
            self.close_button = QPushButton("Close Preview")
            self.close_button.clicked.connect(self.reject)
            if callable(on_saved):
                from .workspace_tabs import compact_button
                self.review.safety.setText("Review the spreadsheet, then confirm Import & Save. Original source remains read-only.")
                self.review.setMinimumSize(0, 0)
                for button in self.review.findChildren(QPushButton):
                    compact_button(button)
                self.review.review_actions.addWidget(compact_button(self.execution_button))
                self.review.review_actions.addWidget(compact_button(self.close_button))
            else:
                layout.addWidget(self.execution_button)
                layout.addWidget(self.close_button)
        except BaseException:
            self.storage.cleanup()
            raise

    def open_execution(self):
        from PySide6.QtWidgets import QMessageBox
        from .generated_import_execution_view import ScopedImportExecutionDialog
        if self._execution_dialog is not None:
            return False
        if callable(self.validate_current):
            try:
                self.validate_current(self.storage.placement)
            except (OSError, ValueError, RuntimeError) as exc:
                self.review.safety.setText(str(exc))
                return False
        if self.review.session is None:
            QMessageBox.warning(self, "No Reviewed Source", "Choose a spreadsheet before opening the sandbox.")
            return False
        if QMessageBox.question(
            self, "Open Disposable Import Sandbox?",
            ("Review unresolved rows and import into a new generated library. Existing Create/Skip choices "
             "will be retained when they remain valid. The original library and source stay unchanged."
             if callable(self.on_saved) else
             "Create an independent writable generated copy? Every row must be reviewed again, "
             "and only that copy can be imported into. The original library and source stay unchanged."),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return False
        try:
            if callable(self.validate_current):
                self.validate_current(self.storage.placement)
            dialog = ScopedImportExecutionDialog(self.storage, self.review.session.plan, self,
                persist_reviewed=callable(self.on_saved), validate_current=self.validate_current)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            QMessageBox.warning(self, "Sandbox Refused", str(exc))
            return False
        self._execution_dialog = dialog
        if callable(self.on_saved):
            # In compact mode the execution phase replaces the preview in the
            # same browser tab. Carry exact explicit preview choices forward.
            try:
                for decision in self.review.session.preview_decisions():
                    number = decision.source_row
                    if decision.action == "create_game":
                        dialog.review.draft.create_new(number)
                        dialog.review.session.approve_new(number)
                    elif decision.action == "skip":
                        dialog.review.draft.skip(number)
                        dialog.review.session.skip(number)
                    else:
                        raise ValueError("Unexpected preview action.")
                    dialog.review.model.announce_changed(number)
                dialog.review._refresh_summary()
                dialog.review._refresh_selection()
                dialog.review.auto_review_ui.after_decision()
            except (ValueError, OSError, RuntimeError) as exc:
                self._execution_dialog = None
                dialog.scope.cleanup()
                dialog.deleteLater()
                QMessageBox.warning(self, "Previous Review Changed", str(exc))
                return False
            dialog.setParent(self, Qt.WindowType.Widget)
            dialog.setModal(False)
            for widget in (self.review, self.execution_button, self.close_button):
                widget.hide()
            self.layout().addWidget(dialog, 1)
            dialog.finished.connect(lambda _result: self._finish_embedded_execution(dialog))
            dialog.show()
            return True
        saved = None
        try:
            dialog.exec()
            saved = dialog.review.saved_result
        finally:
            dialog.scope.cleanup()
            self._execution_dialog = None
            if dialog.scope.retained_directory is not None:
                self.retained_executions.append(dialog.scope.retained_directory)
                QMessageBox.warning(self, "Sandbox Evidence Retained", str(dialog.scope.retained_directory))
            dialog.deleteLater()
        if saved is not None and callable(self.on_saved):
            self.accept()
            self.on_saved(*saved)
        return True

    def _finish_embedded_execution(self, dialog):
        if self._execution_dialog is not dialog:
            return
        saved = dialog.review.saved_result
        self._execution_dialog = None
        dialog.scope.cleanup()
        if dialog.scope.retained_directory is not None:
            self.retained_executions.append(dialog.scope.retained_directory)
        self.layout().removeWidget(dialog)
        dialog.hide()
        dialog.deleteLater()
        for widget in (self.review, self.execution_button, self.close_button):
            widget.show()
        if saved is not None:
            self.accept()
            self.on_saved(*saved)

    def done(self, result):
        if self._execution_dialog is not None:
            self._execution_dialog.reject()
        self.storage.cleanup()
        super().done(result)

