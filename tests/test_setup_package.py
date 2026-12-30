"""Asynchronous offline installer wizard review/confirmation binding."""
import json
from pathlib import Path
import sys
from time import monotonic, sleep

import pytest
from PySide6.QtWidgets import QApplication

from game_archive_manager.setup_package import PackageSetupDialog
from game_archive_manager.core import runtime_package as package
from test_runtime_package import _wheelhouse


def wait(app, dialog, seconds=20):
    deadline = monotonic() + seconds
    while dialog.busy and monotonic() < deadline:
        app.processEvents()
        sleep(0.01)
    assert not dialog.busy


def test_actual_read_only_wizard_review_refuses_existing_target(tmp_path):
    app = QApplication.instance() or QApplication([])
    wheelhouse_dir = tmp_path / "wheelhouse"
    wheelhouse_dir.mkdir()
    wheelhouse = _wheelhouse(wheelhouse_dir)
    target = tmp_path.resolve() / "new-runtime"
    digest = package.create_manifest(wheelhouse, "a" * 40, **package._DEV)
    dialog = PackageSetupDialog(development_mode=True)
    dialog.wheelhouse.setText(str(wheelhouse))
    dialog.manifest.setText(digest)
    dialog.target.setText(str(target))
    assert not dialog.install()
    assert dialog.preview()
    assert not dialog.install_button.isEnabled()
    wait(app, dialog)
    assert dialog._review is not None and not target.exists()
    dialog.confirm.setChecked(True)
    assert dialog.install_button.isEnabled()
    dialog.profile.setCurrentText("balanced")
    assert not dialog.install_button.isEnabled() and not dialog.confirm.isChecked()
    target.mkdir()
    assert dialog.preview()
    wait(app, dialog)
    assert dialog._review is None and not dialog.install_button.isEnabled()
    assert not list(target.iterdir())
    dialog.close()


def test_wizard_requires_exact_preview_then_separate_install_and_receipt(tmp_path, monkeypatch):
    app = QApplication.instance() or QApplication([])
    dialog = PackageSetupDialog(development_mode=True)
    dialog.wheelhouse.setText(str(tmp_path))
    dialog.target.setText(str(tmp_path / "generated"))
    dialog.manifest.setText("b" * 64)
    preview = {"version": 1, "source_sha": "a" * 40, "manifest_sha256": "b" * 64,
               "mode": "standard", "profile": "conservative", "wheel_count": 7,
               "embedded_python": False, "required_bytes": 1000, "available_bytes": 2000}
    receipt = {"runtime_id": "generated", "package_receipt_sha256": "c" * 64,
               "workload_receipt": "generated", "source_sha": "a" * 40}
    invocations = []
    def command(action, snapshot):
        invocations.append((action, snapshot))
        value = preview if action == "preview" else receipt
        return sys.executable, ["-B", "-c", f"print({json.dumps(json.dumps(value))})"]
    monkeypatch.setattr(dialog, "_command", command)
    assert not dialog.install() and not invocations
    assert dialog.preview()
    wait(app, dialog)
    assert not dialog.install_button.isEnabled()
    dialog.confirm.setChecked(True)
    assert dialog.install()
    assert dialog.busy and not dialog.copy_button.isEnabled()
    wait(app, dialog)
    assert dialog.copy_button.isEnabled() and dialog.copy_receipt()
    assert json.loads(QApplication.clipboard().text()) == receipt
    assert [action for action, _ in invocations] == ["preview", "install"]
    assert invocations[0][1] == invocations[1][1]
    dialog.target.setText(str(tmp_path / "different"))
    assert not dialog.copy_button.isEnabled() and not dialog.install_button.isEnabled()
    dialog.close()


def test_package_wizard_requires_explicit_development():
    # Check before constructing a Qt widget: no QApplication needed.
    with pytest.raises(PermissionError):
        PackageSetupDialog()
