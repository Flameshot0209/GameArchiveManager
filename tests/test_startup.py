"""Synthetic startup and update regressions; no real network or database."""
import json
from pathlib import Path
from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget
from game_archive_manager.startup import (
    ASSETS, MAX_RELEASE_BYTES, RELEASES, StartupController, StartupSplash,
    UpdateResult, application_icon, evaluate_release,
)


def app():
    return QApplication.instance() or QApplication([])


def release(tag, **kwargs):
    data = {"tag_name": tag, "draft": False, "prerelease": False}
    data.update(kwargs)
    return json.dumps(data).encode()


def test_branded_resources_are_valid():
    qapp = app()
    assert not application_icon().isNull()
    assert not QPixmap(str(ASSETS / "splash.png")).isNull()
    assert (ASSETS / "app_icon.png").is_file()
    assert (ASSETS / "app_icon.ico").is_file()


def test_stable_release_numeric_and_trusted_url():
    assert evaluate_release(release("v1.10.0", html_url="https://example.com"), "1.9.0") == UpdateResult(
        "available", "v1.10.0", RELEASES + "/tag/v1.10.0")
    assert evaluate_release(release("1.9.0"), "1.9.0").status == "current"
    assert evaluate_release(release("0.9.0"), "1.9.0").status == "current"


def test_update_rejects_malformed_prerelease_draft_and_oversized():
    for payload in (b"{}", b"<html>", release("v1.2.3-beta"), release("1.2.3", draft=True),
                    release("1.2.3", prerelease=True), release("https://example.com"),
                    b"x" * (MAX_RELEASE_BYTES + 1)):
        assert evaluate_release(payload).status == "unavailable"


def test_progress_monotonic_and_smooth():
    qapp = app()
    splash = StartupSplash()
    try:
        splash.set_stage(20, "Initial")
        animation = splash._animation
        animation.setCurrentTime(animation.duration() // 2)
        middle = splash.displayedProgress
        assert 0 < middle < 20
        splash.set_stage(10, "Earlier stage")
        assert splash._target == 20
        assert splash.displayedProgress >= middle
        splash.set_stage(75, "Next")
        assert splash.displayedProgress >= middle
        animation.setCurrentTime(animation.duration())
        assert splash.displayedProgress == 75
    finally:
        splash.stop()


class FakeChecker(QObject):
    finished = Signal(object)

    def __init__(self):
        super().__init__()
        self.started = False
        self.cancelled = False

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True


def test_offline_startup_waits_for_check_and_opens_once():
    qapp = app()
    checker = FakeChecker()
    window = QWidget()
    controller = StartupController(qapp, lambda: window, checker)
    opened = []
    controller.opened.connect(opened.append)
    try:
        controller.start()
        QTest.qWait(80)
        assert checker.started
        assert controller.window is window
        assert controller.splash._target == 75
        assert not window.isVisible()
        checker.finished.emit(UpdateResult("unavailable"))
        QTest.qWait(250)
        assert window.isVisible()
        assert opened == [window]
        assert controller.splash.displayedProgress == 100
        checker.finished.emit(UpdateResult("current"))
        assert opened == [window]
    finally:
        controller.splash.stop()
        window.close()
        controller.deleteLater()


def test_window_failure_cancels_update_and_closes_splash():
    qapp = app()
    checker = FakeChecker()

    def fail():
        raise RuntimeError("synthetic window failure")

    controller = StartupController(qapp, fail, checker)
    failures = []
    controller.failed.connect(failures.append)
    try:
        controller.start()
        QTest.qWait(80)
        assert len(failures) == 1
        assert checker.cancelled
        assert not controller.splash.isVisible()
        assert controller.splash._target < 100
    finally:
        controller.splash.stop()
        controller.deleteLater()


def test_timeout_completes_once_without_network():
    from game_archive_manager.startup import UpdateChecker
    qapp = app()
    checker = UpdateChecker()
    results = []
    checker.finished.connect(results.append)
    checker._timeout()
    checker._timeout()
    checker.start()
    assert results == [UpdateResult("unavailable")]
    assert checker._reply is None

def test_owned_application_check_does_not_wait_for_network(monkeypatch):
    from game_archive_manager import startup
    qapp = app()
    checker = FakeChecker()
    window = QWidget()
    seen = []
    monkeypatch.setattr(startup, "show_update_notice", lambda w, result: seen.append((w, result)))
    window.show()
    try:
        assert startup.start_application_update_check(window, checker) is checker
        assert window.isVisible()
        QTest.qWait(10)
        assert checker.started and window.isVisible()
        checker.finished.emit(UpdateResult("unavailable"))
        assert seen == [(window, UpdateResult("unavailable"))]
    finally:
        window.close()
        checker.cancel()
