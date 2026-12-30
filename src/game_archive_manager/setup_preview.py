"""Standalone development setup preview; no installation or persistent changes.

Run python -m game_archive_manager.setup_preview --development-mode.
Only clicking Assess reads host hardware and the explicitly selected drive.
"""
from argparse import ArgumentParser
import sys

from PySide6.QtCore import QProcess, QTimer
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDialog, QFormLayout, QHBoxLayout, QLabel, QLineEdit,
    QPlainTextEdit, QPushButton, QVBoxLayout,
)

from .core.runtime_child import runtime_module_command
from .core.setup_assessment import GIB, MODES, PROFILES, decode, normalize_drive_root, preview_layout, recommend

_TIMEOUT_MS = 10000


def _assessment_command(root):
    return runtime_module_command("game_archive_manager.core.setup_assessment",
                                  ["--root", root, "--native-metadata-authorized"])


def _size(n):
    return "Unknown" if n is None else f"{n / GIB:.2f} GiB"


def _show(value):
    return "Unknown" if value is None else str(value)


class SetupPreview(QDialog):
    def __init__(self, *, development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit development-only setup preview required.")
        super().__init__()
        self.setWindowTitle("Game Archive Manager - Setup assessment preview")
        self.resize(800, 690)
        self._assessment = None
        self._pending_root = None
        self._failure = None
        self._process = QProcess(self)
        self._process.finished.connect(self._finished)
        self._process.errorOccurred.connect(self._process_error)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._timed_out)
        outer = QVBoxLayout(self)
        heading = QLabel("Choose storage and workload")
        heading.setStyleSheet("font-size: 19pt; font-weight: bold;")
        outer.addWidget(heading)
        intro = QLabel("Development preview only. No files will be installed, no data moved, "
                       "and no worker limits applied. Hardware and selected volume metadata stay local.")
        intro.setWordWrap(True)
        outer.addWidget(intro)
        form = QFormLayout()
        self.root = QLineEdit()
        self.root.setObjectName("setupDriveRoot")
        self.root.setPlaceholderText("E:\\")
        # Do not truncate an invalid pasted path into a valid root.
        self.root.setMaxLength(300)
        self.folder = QLineEdit("GameArchiveManager")
        self.folder.setObjectName("setupFolder")
        self.folder.setMaxLength(300)
        self.mode = QComboBox()
        for label, value in (("Use recommendation", None), ("Standard", MODES[0]), ("Portable", MODES[1])):
            self.mode.addItem(label, value)
        self.profile = QComboBox()
        for label, value in (("Use recommendation", None), ("Conservative", PROFILES[0]),
                             ("Balanced", PROFILES[1]), ("Performance (unvalidated trial)", PROFILES[2])):
            self.profile.addItem(label, value)
        form.addRow("Selected local drive root", self.root)
        form.addRow("Proposed folder (relative)", self.folder)
        form.addRow("Installation mode", self.mode)
        form.addRow("Workload preference", self.profile)
        outer.addLayout(form)
        actions = QHBoxLayout()
        self.assess = QPushButton("Assess hardware and selected drive")
        self.assess.clicked.connect(self._start)
        actions.addWidget(self.assess)
        self.cancel_read = QPushButton("Cancel assessment")
        self.cancel_read.setEnabled(False)
        self.cancel_read.clicked.connect(self._cancel)
        actions.addWidget(self.cancel_read)
        actions.addStretch(1)
        outer.addLayout(actions)
        self.status = QLabel("Select a drive root. Nothing has been probed.")
        self.status.setWordWrap(True)
        outer.addWidget(self.status)
        self.report = QPlainTextEdit()
        self.report.setReadOnly(True)
        outer.addWidget(self.report, 1)
        close = QPushButton("Close preview")
        close.clicked.connect(self.close)
        outer.addWidget(close)
        self.root.textChanged.connect(self._invalidate)
        self.folder.textChanged.connect(self._render)
        self.mode.currentIndexChanged.connect(self._render)
        self.profile.currentIndexChanged.connect(self._render)
        self._render()

    def _invalidate(self, *_):
        self._assessment = None
        if self._pending_root is not None:
            self._failure = "Selected drive changed during assessment. Assess again."
            self._process.kill()
        self.status.setText("Selected drive changed. Assess again for fresh evidence.")
        self._render()

    def _start(self):
        if self._process.state() != QProcess.ProcessState.NotRunning or self._pending_root is not None:
            return
        self._assessment = None
        try:
            root = normalize_drive_root(self.root.text())
        except ValueError as exc:
            self.status.setText(str(exc))
            self._render()
            return
        self._pending_root = root
        self._failure = None
        self.assess.setEnabled(False)
        self.root.setEnabled(False)
        self.cancel_read.setEnabled(True)
        self.status.setText("Reading selected volume metadata. No storage benchmark is running.")
        self._render()
        self._timer.start(_TIMEOUT_MS)
        program, args = _assessment_command(root)
        self._process.start(program, args)

    def _timed_out(self):
        if self._pending_root is not None:
            self._failure = "Assessment timed out. No hardware result retained."
            self._process.kill()

    def _cancel(self):
        if self._pending_root is not None:
            self._failure = "Assessment cancelled. No hardware result retained."
            self._process.kill()

    def _process_error(self, error):
        if self._pending_root is None:
            return
        if error == QProcess.ProcessError.FailedToStart:
            self._complete(None, "Assessment process could not start. No hardware result retained.")
        elif self._failure is None:
            self._failure = "Assessment process failed. No hardware result retained."

    def _complete(self, observation, message):
        self._timer.stop()
        self._assessment = observation
        self._pending_root = None
        self._failure = None
        self.assess.setEnabled(True)
        self.root.setEnabled(True)
        self.cancel_read.setEnabled(False)
        self.status.setText(message)
        self._render()

    def _finished(self, code, exit_status):
        if self._pending_root is None:
            return
        raw = bytes(self._process.readAllStandardOutput())
        self._process.readAllStandardError()
        if self._failure or code != 0 or exit_status != QProcess.ExitStatus.NormalExit:
            self._complete(None, self._failure or "Assessment failed. No hardware result retained.")
            return
        try:
            current = normalize_drive_root(self.root.text())
            if current != self._pending_root:
                raise ValueError("Selected drive changed while assessment was running.")
            result = decode(raw, expected_root=current)
        except (ValueError, TypeError, RecursionError):
            self._complete(None, "Invalid or stale assessment result. Assess again.")
            return
        self._complete(result, "Read-only assessment collected. Recommendations are provisional.")

    def _render(self, *_):
        a = self._assessment
        mode, profile = self.mode.currentData(), self.profile.currentData()
        if a is None:
            lines = ["Hardware and storage: not assessed.",
                     "Trial workload recommendation: Conservative until evidence is available."]
            resolved_mode, resolved_profile = mode, profile or "conservative"
        else:
            h, s = a.host, a.storage
            rec = recommend(a)
            lines = ["HOST",
                     f"System: {_show(h.system)} | build: {_show(h.windows_build)} | architecture: {_show(h.architecture)}",
                     f"CPU: {_show(h.cpu_model)} | logical: {_show(h.logical_cpus)} | usable: {_show(h.usable_cpus)}",
                     f"RAM: {_size(h.total_memory)} total / {_size(h.available_memory)} available",
                     "", "SELECTED STORAGE",
                     f"Root: {s.root} | Windows class: {s.kind} | filesystem: {_show(s.filesystem)}",
                     f"Caller available: {_size(s.caller_available)} / caller capacity: {_size(s.caller_capacity)}",
                     f"Volume free: {_size(s.volume_free)} | read-only: {_show(s.read_only)}",
                     f"Volume identity rechecked: {'Yes' if s.identity_rechecked else 'No'}"]
            if s.issue:
                lines.append(s.issue)
            lines += ["", "RECOMMENDATION (not a shipping hardware requirement)",
                      f"Installation: {rec.mode.title() if rec.mode else 'No recommendation'}",
                      f"Trial profile: {rec.profile.title()}",
                      *[f"- {reason}" for reason in rec.reasons],
                      *[f"- {warning}" for warning in rec.storage_warnings]]
            resolved_mode, resolved_profile = mode or rec.mode, profile or rec.profile
        lines += ["", "YOUR SELECTION",
                  f"Installation: {resolved_mode.title() if resolved_mode else 'Choose a mode'}"
                  + (" (manual)" if mode else " (recommended if available)"),
                  f"Workload preference: {resolved_profile.title()}" + (" (manual)" if profile else " (recommended)"),
                  "All profiles are intended to retain the same features. No concurrency limits are applied here."]
        if resolved_mode:
            try:
                preview = preview_layout(self.root.text(), self.folder.text(), resolved_mode)
            except ValueError as exc:
                lines += ["", f"Location proposal unavailable: {exc}"]
            else:
                lines += ["", "PROPOSED LOCATIONS - not checked or created",
                          *[f"{label}: {path}" for label, path in preview.locations]]
                if resolved_mode == "standard":
                    lines.append("Standard data destinations remain subject to installer design and review.")
        lines += ["", "Final portability, storage safety and minimum specifications require implementation and benchmarks."]
        self.report.setPlainText("\n".join(lines))

    def _drain(self):
        if self._process.state() == QProcess.ProcessState.NotRunning:
            return True
        self._cancel()
        if self._process.waitForFinished(1000):
            return True
        self.status.setText("Waiting for read-only assessment to stop. Close again shortly.")
        return False

    def closeEvent(self, event):
        if not self._drain():
            event.ignore()
            return
        super().closeEvent(event)

    def reject(self):
        if self._drain():
            super().reject()


def main(argv=None):
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--development-mode", action="store_true", required=True)
    parser.parse_args(argv)
    app = QApplication(sys.argv[:1])
    dialog = SetupPreview(development_mode=True)
    dialog.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())

