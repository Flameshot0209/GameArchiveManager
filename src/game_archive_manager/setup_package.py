"""Explicit generated-only offline installation wizard, separate from production."""
import argparse
import json
from pathlib import Path
import re
import sys

from PySide6.QtCore import QProcess
from PySide6.QtWidgets import (QApplication, QCheckBox, QComboBox, QDialog, QFileDialog,
                               QFormLayout, QHBoxLayout, QLabel, QLineEdit, QPlainTextEdit,
                               QPushButton, QVBoxLayout)

from .core.runtime_child import runtime_module_command

_MAX_OUTPUT = 128 * 1024


class PackageSetupDialog(QDialog):
    def __init__(self, *, development_mode=False):
        if development_mode is not True:
            raise PermissionError("Explicit generated-only package wizard required.")
        super().__init__()
        self.setWindowTitle("Game Archive Manager — generated offline setup")
        self.resize(760, 560)
        self._review = self._receipt = self._active = self._process = None
        self._overflow = False
        self._output = bytearray()
        layout = QVBoxLayout(self)
        detail = QLabel("Install a reviewed offline package into a new generated runtime. "
                        "Existing runtime folders, real libraries and archives are never adopted. "
                        "Portable can include the verified official embedded Python archive.")
        detail.setWordWrap(True)
        layout.addWidget(detail)
        form = QFormLayout()
        self.wheelhouse = QLineEdit()
        self.manifest = QLineEdit()
        self.target = QLineEdit()
        self.embedded = QLineEdit()
        self.mode = QComboBox()
        self.mode.addItems(["standard", "portable"])
        self.profile = QComboBox()
        self.profile.addItems(["conservative", "balanced"])
        self._browse = []
        for label, field, directory in (("Reviewed wheelhouse", self.wheelhouse, True),
                                        ("New runtime folder", self.target, True),
                                        ("Official embedded Python ZIP (optional)", self.embedded, False)):
            row = QHBoxLayout()
            row.addWidget(field, 1)
            button = QPushButton("Browse parent…" if field is self.target else "Browse…")
            button.clicked.connect(lambda checked=False, field=field, directory=directory: self._choose(field, directory))
            self._browse.append(button)
            row.addWidget(button)
            form.addRow(label, row)
        form.addRow("Independent manifest SHA-256", self.manifest)
        form.addRow("Edition", self.mode)
        form.addRow("Resource profile", self.profile)
        layout.addLayout(form)
        self.preview_button = QPushButton("Review installation")
        self.install_button = QPushButton("Install generated package")
        self.confirm = QCheckBox("Create the exact reviewed new generated runtime")
        self.copy_button = QPushButton("Copy independent launch receipt")
        self.cancel_preview = QPushButton("Cancel review")
        self.status = QLabel("Select the reviewed wheelhouse, manifest digest and new target.")
        self.status.setWordWrap(True)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        controls = QHBoxLayout()
        for item in (self.preview_button, self.install_button, self.cancel_preview, self.copy_button):
            controls.addWidget(item)
        layout.addWidget(self.confirm)
        layout.addLayout(controls)
        layout.addWidget(self.status)
        layout.addWidget(self.details, 1)
        self._fields = (self.wheelhouse, self.manifest, self.target, self.embedded, self.mode, self.profile)
        for control in self._fields[:4]:
            control.textChanged.connect(self._invalidate)
        for control in self._fields[4:]:
            control.currentTextChanged.connect(self._invalidate)
        self.confirm.toggled.connect(self._refresh)
        self.preview_button.clicked.connect(self.preview)
        self.install_button.clicked.connect(self.install)
        self.copy_button.clicked.connect(self.copy_receipt)
        self.cancel_preview.clicked.connect(self._cancel)
        self._refresh()

    @property
    def busy(self):
        return self._process is not None

    def _choose(self, field, directory):
        if self.busy:
            return
        if directory:
            path = QFileDialog.getExistingDirectory(self, "Select folder")
            if path and field is self.target:
                # Select an existing parent, then explicitly name a new child.
                path = str(Path(path) / "GAM Generated Runtime")
        else:
            path, _ = QFileDialog.getOpenFileName(self, "Select official embedded interpreter", "", "ZIP archive (*.zip)")
        if path:
            field.setText(path)

    def _snapshot(self):
        return (self.wheelhouse.text().strip(), self.manifest.text().strip(), self.target.text().strip(),
                self.mode.currentText(), self.profile.currentText(), self.embedded.text().strip())

    def _invalidate(self, *_):
        self._review = self._receipt = None
        self.confirm.setChecked(False)
        self.details.clear()
        self.status.setText("Selection changed; review the exact new target before installation.")
        self._refresh()

    def _refresh(self, *_):
        busy = self.busy
        valid_review = self._review is not None and self._review[0] == self._snapshot()
        for control in (*self._fields, *self._browse):
            control.setEnabled(not busy)
        self.preview_button.setEnabled(not busy)
        self.confirm.setEnabled(not busy and valid_review)
        self.install_button.setEnabled(not busy and valid_review and self.confirm.isChecked())
        self.copy_button.setEnabled(not busy and self._receipt is not None)
        self.cancel_preview.setEnabled(busy and self._active is not None and self._active[0] == "preview")

    def _command(self, action, snapshot):
        wheelhouse, digest, target, mode, profile, embedded = snapshot
        if not Path(wheelhouse).is_absolute() or not Path(target).is_absolute() or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError("Absolute wheelhouse and new runtime paths plus an independently reviewed SHA-256 are required.")
        args = [action, "--development-mode", "--wheelhouse", wheelhouse, "--manifest-sha", digest,
                "--target", target, "--mode", mode, "--profile", profile]
        if embedded:
            if not Path(embedded).is_absolute():
                raise ValueError("Embedded archive path must be explicit and absolute.")
            args += ["--embedded-python", embedded]
        if action == "install":
            args.append("--confirm")
        return runtime_module_command("game_archive_manager.core.runtime_package", args)

    def preview(self):
        return self._start("preview")

    def install(self):
        if not self.install_button.isEnabled() or not self.confirm.isChecked():
            return False
        return self._start("install")

    def _start(self, action):
        if self.busy:
            return False
        snapshot = self._snapshot()
        if action == "install" and (self._review is None or self._review[0] != snapshot
                                    or not self.confirm.isChecked()):
            return False
        try:
            executable, args = self._command(action, snapshot)
        except (ValueError, OSError) as exc:
            self.status.setText(str(exc))
            return False
        reviewed_source = self._review[1]["source_sha"] if action == "install" else None
        self._review = self._receipt = None
        self.confirm.setChecked(False)
        self.details.clear()
        self._output = bytearray()
        self._overflow = False
        proc = QProcess(self)
        proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        proc.readyReadStandardOutput.connect(self._drain)
        proc.finished.connect(self._finished)
        proc.errorOccurred.connect(self._error)
        self._process = proc
        self._active = (action, snapshot, reviewed_source)
        self.status.setText("Reviewing exact wheelhouse and headroom…" if action == "preview"
                            else "Installing the generated runtime. Do not disconnect media; wait for a recorded result.")
        self._refresh()
        proc.start(executable, args)
        return True

    def _drain(self):
        if self._process is None:
            return
        chunk = bytes(self._process.readAllStandardOutput())
        if len(self._output) + len(chunk) > _MAX_OUTPUT:
            self._overflow = True
        elif not self._overflow:
            self._output.extend(chunk)

    def _error(self, error):
        if self._process is not None and error == QProcess.ProcessError.FailedToStart:
            self._end(False)

    def _finished(self, code, status):
        if self._process is not None:
            self._drain()
            self._end(code == 0 and status == QProcess.ExitStatus.NormalExit and not self._overflow)

    def _end(self, passed):
        proc, active = self._process, self._active
        self._process = self._active = None
        if proc is not None:
            proc.deleteLater()
        action, snapshot, reviewed_source = active
        try:
            if not passed or self._snapshot() != snapshot:
                raise ValueError("Process refused or output was incomplete.")
            # pip may report progress before the final bounded result line.
            result = json.loads(bytes(self._output).strip().splitlines()[-1].decode("utf-8"))
            if type(result) is not dict:
                raise ValueError("Missing generated package result.")
            if action == "preview":
                if (set(result) != {"version", "source_sha", "manifest_sha256", "mode", "profile", "wheel_count",
                        "embedded_python", "required_bytes", "available_bytes"}
                        or result["version"] != 1 or type(result["source_sha"]) is not str
                        or not re.fullmatch("[0-9a-f]{40}", result["source_sha"])
                        or type(result["required_bytes"]) is not int or type(result["available_bytes"]) is not int
                        or not 0 < result["required_bytes"] <= result["available_bytes"]
                        or (result["manifest_sha256"], result["mode"], result["profile"], result["embedded_python"])
                        != (snapshot[1], snapshot[3], snapshot[4], bool(snapshot[5]))):
                    raise ValueError("Review result differs from selected setup.")
                self._review = (snapshot, result)
                self.details.setPlainText(json.dumps(result, indent=2))
                self.status.setText("Review complete. Explicitly confirm the exact new runtime to install.")
            else:
                if (set(result) != {"runtime_id", "package_receipt_sha256", "workload_receipt", "source_sha"}
                        or result["source_sha"] != reviewed_source
                        or not re.fullmatch("[0-9a-f]{64}", result["package_receipt_sha256"])
                        or type(result["workload_receipt"]) is not str):
                    raise ValueError("Invalid installed receipt.")
                self._receipt = result
                self.status.setText("Generated package installed. Copy and retain the launch receipt independently. No production data was installed.")
                self.details.setPlainText(json.dumps(result, indent=2))
        except (ValueError, TypeError, IndexError, UnicodeError):
            self.status.setText("Review or install not certified. Existing data was not adopted; retain any partial generated runtime for inspection.")
        self._refresh()

    def _cancel(self):
        if self.busy and self._active[0] == "preview":
            self._process.kill()

    def copy_receipt(self):
        if not self.busy and self._receipt is not None:
            QApplication.clipboard().setText(json.dumps(self._receipt, sort_keys=True))
            return True
        return False

    def closeEvent(self, event):
        if self.busy:
            event.ignore()
            self.status.setText("Wait for the generated process to stop before closing.")
        else:
            super().closeEvent(event)

    def reject(self):
        if not self.busy:
            super().reject()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--development-mode", action="store_true", required=True)
    parser.parse_args(argv)
    app = QApplication([])
    dialog = PackageSetupDialog(development_mode=True)
    dialog.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
