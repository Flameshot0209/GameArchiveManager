"""Standalone setup preview: synthetic and real read-only child process tests."""
from dataclasses import replace
import sys
import time

import pytest
from PySide6.QtWidgets import QApplication
from PySide6.QtTest import QTest

from game_archive_manager import setup_preview as ui
from game_archive_manager.core import setup_assessment as setup
from test_setup_assessment import HOST, DISK, ROOT


@pytest.fixture
def dialog():
    app = QApplication.instance() or QApplication([])
    d = ui.SetupPreview(development_mode=True)
    d.show()
    yield d
    d.close()
    app.processEvents()


def wait(d, seconds=15):
    end = time.monotonic()+seconds
    while not d.assess.isEnabled() and time.monotonic() < end:
        QTest.qWait(20)
    assert d.assess.isEnabled(), d.status.text()


def command(monkeypatch, text):
    monkeypatch.setattr(ui, "_assessment_command", lambda root: (sys.executable, ["-B", "-c", text]))


def test_no_implicit_probe_and_invalid_root(dialog, monkeypatch):
    def fail(*_):
        pytest.fail("Unexpected native child")
    monkeypatch.setattr(ui, "_assessment_command", fail)
    assert "not assessed" in dialog.report.toPlainText()
    dialog.root.setText("E:\\path")
    dialog.assess.click()
    assert dialog.assess.isEnabled()
    assert dialog._assessment is None


def test_child_result_manual_preferences_and_stale_root(dialog, monkeypatch):
    a = setup.Assessment(HOST, replace(DISK, kind="removable"))
    command(monkeypatch, "print("+repr(setup.encode(a))+")")
    dialog.root.setText(ROOT)
    dialog.assess.click()
    wait(dialog)
    assert dialog._assessment == a
    report = dialog.report.toPlainText()
    assert "Installation: Portable" in report
    assert "Trial profile: Conservative" in report
    assert ROOT+"GameArchiveManager\\work\\downloads" in report
    dialog.profile.setCurrentIndex(3)
    dialog.mode.setCurrentIndex(1)
    report = dialog.report.toPlainText()
    assert "Installation: Standard (manual)" in report
    assert "Workload preference: Performance (manual)" in report
    assert "No concurrency limits are applied" in report
    dialog.root.setText("F:\\")
    assert dialog._assessment is None and "Synthetic CPU" not in dialog.report.toPlainText()
    assert "Installation: Standard (manual)" in dialog.report.toPlainText()


@pytest.mark.parametrize("kind", ["invalid", "wrong_drive", "nonzero"])
def test_failed_or_stale_child_is_not_adopted(dialog, monkeypatch, kind):
    if kind == "invalid":
        code = "print('not json')"
    elif kind == "wrong_drive":
        a = setup.Assessment(HOST, replace(DISK, root="F:\\"))
        code = "print("+repr(setup.encode(a))+")"
    else:
        code = "raise SystemExit(4)"
    command(monkeypatch, code)
    dialog.root.setText(ROOT)
    dialog.assess.click()
    wait(dialog)
    assert dialog._assessment is None and "not assessed" in dialog.report.toPlainText()


@pytest.mark.parametrize("cancel", [False, True])
def test_timeout_and_cancel_discard_child(dialog, monkeypatch, cancel):
    monkeypatch.setattr(ui, "_TIMEOUT_MS", 250 if not cancel else 10000)
    command(monkeypatch, "import time; time.sleep(30)")
    dialog.root.setText(ROOT)
    dialog.assess.click()
    if cancel:
        QTest.qWait(50)
        dialog.cancel_read.click()
    wait(dialog)
    assert dialog._assessment is None
    assert ("cancelled" if cancel else "timed out") in dialog.status.text()
    assert dialog._process.state() == ui.QProcess.ProcessState.NotRunning


def test_close_drains_assessment(dialog, monkeypatch):
    command(monkeypatch, "import time; time.sleep(30)")
    dialog.root.setText(ROOT)
    dialog.assess.click()
    QTest.qWait(50)
    dialog.close()
    assert dialog._process.state() == ui.QProcess.ProcessState.NotRunning


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows preview selected temporary drive")
def test_real_selected_drive_child(dialog, tmp_path):
    dialog.root.setText(tmp_path.anchor)
    dialog.assess.click()
    wait(dialog)
    assert dialog._assessment is not None, dialog.status.text()
    assert dialog._assessment.host.total_memory
    assert dialog._assessment.storage.identity_rechecked
    assert not tuple(tmp_path.iterdir())
