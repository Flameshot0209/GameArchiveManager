"""Branded, cumulative desktop startup. No database or archive mutations."""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sys

from PySide6.QtCore import (
    QEasingCurve, QObject, Property, QPropertyAnimation, QRectF, QTimer, Qt,
    QUrl, Signal,
)
from PySide6.QtGui import QColor, QDesktopServices, QFont, QIcon, QLinearGradient, QPainter, QPainterPath, QPixmap
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkReply, QNetworkRequest
from PySide6.QtWidgets import QApplication, QMessageBox, QSplashScreen

from . import __version__

ASSETS = Path(__file__).resolve().parent / "assets" / "branding"
RELEASES = "https://github.com/Flameshot0209/GameArchiveManager/releases"
LATEST_RELEASE = "https://api.github.com/repos/Flameshot0209/GameArchiveManager/releases/latest"
_VERSION = re.compile(r"v?(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})", re.ASCII)
MAX_RELEASE_BYTES = 65536
UPDATE_TIMEOUT_MS = 2500
SIGNED_UPDATE_TIMEOUT_MS = 12000
SIGNED_UPDATE_RETRY_MS = 2000
SIGNED_UPDATE_ATTEMPTS = 2


def application_icon() -> QIcon:
    """Use packaged resources, independent of the working directory."""
    return QIcon(str(ASSETS / "app_icon.ico"))


def configure_windows_identity() -> None:
    """Give Python-launched windows a stable application taskbar identity."""
    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "GameArchiveManager.Desktop"
            )
        except (AttributeError, OSError):
            pass


def _taskbar_properties(launcher):
    # The shell refreshes its taskbar metadata when the window ID is set.
    # Set the relaunch command/icon/name first, then the ID. Use the actual
    # native C# launcher's verified RT_GROUP_ICON resource (32512).
    return (
        (2, f'"{launcher}"'),
        (3, f"{launcher},-32512"),
        (4, "Game Archive Manager"),
        (5, "GameArchiveManager.Desktop"),
    )


def apply_windows_taskbar_identity(window, launcher):
    """Set per-window shell relaunch properties for the branded native launcher."""
    if sys.platform != "win32" or QApplication.platformName() != "windows":
        return False
    from ctypes import wintypes
    from uuid import UUID
    if launcher is None or not Path(launcher).is_file():
        return False

    class GUID(ctypes.Structure):
        _fields_ = [("bytes", ctypes.c_ubyte * 16)]

        @classmethod
        def parse(cls, value):
            return cls((ctypes.c_ubyte * 16).from_buffer_copy(UUID(value).bytes_le))

    class PROPERTYKEY(ctypes.Structure):
        _fields_ = [("fmtid", GUID), ("pid", wintypes.DWORD)]

    class PROPVARIANT(ctypes.Structure):
        _fields_ = [("vt", ctypes.c_ushort), ("reserved", ctypes.c_ushort * 3),
                    ("data", ctypes.c_void_p * 2)]

    store = ctypes.c_void_p()
    try:
        get_store = ctypes.windll.shell32.SHGetPropertyStoreForWindow
        get_store.argtypes = [wintypes.HWND, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
        get_store.restype = ctypes.c_long
        iid = GUID.parse("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99")
        if get_store(int(window.winId()), ctypes.byref(iid), ctypes.byref(store)) < 0 or not store:
            return False
        vtable = ctypes.cast(store, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        set_value = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p,
                    ctypes.POINTER(PROPERTYKEY), ctypes.POINTER(PROPVARIANT))(vtable[6])
        commit = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vtable[7])
        release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])
        fmtid = GUID.parse("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3")
        try:
            for pid, value in _taskbar_properties(launcher):
                key, variant = PROPERTYKEY(fmtid, pid), PROPVARIANT()
                # InitPropVariantFromString is an inline SDK helper, not a
                # propsys.dll export. Construct a borrowed VT_LPWSTR instead.
                # IPropertyStore.SetValue copies the value synchronously; the
                # buffer remains alive for the call and must not be freed by
                # PropVariantClear (it was not allocated by COM).
                buffer = ctypes.create_unicode_buffer(value)
                variant.vt = 31  # VT_LPWSTR
                variant.data[0] = ctypes.cast(buffer, ctypes.c_void_p).value
                if set_value(store, ctypes.byref(key), ctypes.byref(variant)) < 0:
                    return False
            return commit(store) >= 0
        finally:
            release(store)
    except (AttributeError, OSError, ValueError):
        return False


@dataclass(frozen=True)
class UpdateResult:
    status: str
    version: str = ""
    url: str = ""
    authenticated_release: object = None
    detail: str = ""


def stable_version(value):
    if not isinstance(value, str):
        return None
    match = _VERSION.fullmatch(value)
    return tuple(map(int, match.groups())) if match else None


def evaluate_release(payload: bytes, current: str = __version__) -> UpdateResult:
    """Compare stable numeric versions; never execute or trust release URLs."""
    if len(payload) > MAX_RELEASE_BYTES:
        return UpdateResult("unavailable")
    try:
        data = json.loads(payload)
    except (ValueError, UnicodeError):
        return UpdateResult("unavailable")
    if not isinstance(data, dict) or data.get("draft") is not False or data.get("prerelease") is not False:
        return UpdateResult("unavailable")
    tag = data.get("tag_name")
    installed, latest = stable_version(current), stable_version(tag)
    if installed is None or latest is None:
        return UpdateResult("unavailable")
    if latest > installed:
        return UpdateResult("available", tag, f"{RELEASES}/tag/{tag}")
    return UpdateResult("current", tag)


class UpdateChecker(QObject):
    """Single nonblocking, size/time-bounded release lookup, no credentials."""
    finished = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._manager = QNetworkAccessManager(self)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._timeout)
        self._reply = None
        self._payload = bytearray()
        self._started = False
        self._done = False

    def start(self):
        if self._started or self._done:
            return
        self._started = True
        request = QNetworkRequest(QUrl(LATEST_RELEASE))
        request.setRawHeader(b"Accept", b"application/vnd.github+json")
        request.setRawHeader(b"User-Agent", f"GameArchiveManager/{__version__}".encode("ascii"))
        request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                             QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        request.setTransferTimeout(UPDATE_TIMEOUT_MS)
        self._reply = self._manager.get(request)
        self._reply.setReadBufferSize(MAX_RELEASE_BYTES)
        self._reply.readyRead.connect(self._read)
        self._reply.finished.connect(self._received)
        self._timer.start(UPDATE_TIMEOUT_MS)

    def _read(self):
        if self._done or self._reply is None:
            return
        self._payload.extend(bytes(self._reply.readAll()))
        if len(self._payload) > MAX_RELEASE_BYTES:
            self._complete(UpdateResult("unavailable"))

    def _received(self):
        if self._done or self._reply is None:
            return
        self._read()
        if self._done:
            return
        ok = (self._reply.error() == QNetworkReply.NetworkError.NoError
              and self._reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute) == 200)
        self._complete(evaluate_release(bytes(self._payload)) if ok else UpdateResult("unavailable"))

    def _timeout(self):
        self._complete(UpdateResult("unavailable"))

    def _complete(self, result):
        if self._done:
            return
        self.cancel()
        self.finished.emit(result)

    def cancel(self):
        self._done = True
        self._timer.stop()
        reply, self._reply = self._reply, None
        if reply is not None:
            if reply.isRunning():
                reply.abort()
            reply.deleteLater()


class SignedUpdateChecker(UpdateChecker):
    """Bounded nonblocking authenticated workspace lookup, with one retry."""
    def __init__(self, parent=None, *, edition, channel=None):
        super().__init__(parent)
        self.edition = edition
        self.channel = channel
        self.attempts = 0
        self._retry_timer = QTimer(self)
        self._retry_timer.setSingleShot(True)
        self._retry_timer.timeout.connect(self._request_safely)

    def start(self):
        if self._started or self._done:
            return
        if self.channel is None:
            self._complete(UpdateResult("unavailable"))
            return
        self._started = True
        self._request_safely()

    def _request_safely(self):
        try:
            self._request()
        except (RuntimeError, ValueError, OSError):
            self._retry_or_finish("request could not start")

    def _request(self):
        if self._done:
            return
        self.attempts += 1
        self._payload.clear()
        request = QNetworkRequest(QUrl(self.channel.manifest_url))
        request.setRawHeader(b"Accept", b"application/json")
        request.setRawHeader(b"User-Agent", f"GameArchiveManager/{__version__}".encode("ascii"))
        request.setAttribute(QNetworkRequest.Attribute.RedirectPolicyAttribute,
                             QNetworkRequest.RedirectPolicy.ManualRedirectPolicy)
        request.setAttribute(QNetworkRequest.Attribute.CacheLoadControlAttribute,
                             QNetworkRequest.CacheLoadControl.AlwaysNetwork)
        request.setTransferTimeout(SIGNED_UPDATE_TIMEOUT_MS)
        self._reply = reply = self._manager.get(request)
        reply.setReadBufferSize(MAX_RELEASE_BYTES)
        reply.readyRead.connect(lambda: self._read() if self._reply is reply else None)
        reply.finished.connect(lambda: self._received() if self._reply is reply else None)
        self._timer.start(SIGNED_UPDATE_TIMEOUT_MS)

    def _retry_or_finish(self, detail):
        if self._done:
            return
        self._timer.stop()
        reply, self._reply = self._reply, None
        if reply is not None:
            if reply.isRunning():
                reply.abort()
            reply.deleteLater()
        if self.attempts < SIGNED_UPDATE_ATTEMPTS:
            self._retry_timer.start(SIGNED_UPDATE_RETRY_MS)
        else:
            self._complete(UpdateResult("unavailable", detail=detail))

    def _timeout(self):
        self._retry_or_finish("network timeout")

    def _read(self):
        if self._done or self._reply is None:
            return
        self._payload.extend(bytes(self._reply.readAll()))
        if len(self._payload) > MAX_RELEASE_BYTES:
            self._complete(UpdateResult("unavailable", detail="response exceeded size limit"))

    def _received(self):
        if self._done or self._reply is None:
            return
        self._read()
        if self._done:
            return
        status = self._reply.attribute(QNetworkRequest.Attribute.HttpStatusCodeAttribute)
        error = self._reply.error()
        if error != QNetworkReply.NetworkError.NoError or status != 200:
            # Retry only transient network/server failures. Never accept a
            # redirect, a signature failure or an unauthorized response.
            detail = f"HTTP {status}" if status is not None else f"network error {error.name}"
            if status is None or status in (408, 429, 500, 502, 503, 504):
                self._retry_or_finish(detail)
            else:
                self._complete(UpdateResult("unavailable", detail=detail))
            return
        raw = bytes(self._payload)
        try:
            release = self.channel.verify(raw, current=__version__, edition=self.edition)
        except (ValueError, TypeError, OSError):
            # Authenticate again only to distinguish a current/older valid
            # feed from invalid metadata; this result can never offer install.
            try:
                known = self.channel.verify(raw, current="0.0.0", edition=self.edition)
                if stable_version(known.version) <= stable_version(__version__):
                    self._complete(UpdateResult("current", known.version))
                    return
            except (ValueError, TypeError, OSError):
                pass
            self._complete(UpdateResult("unavailable", detail="release authentication or version validation failed"))
            return
        self._complete(UpdateResult("available", release.version, self.channel.notes_url, release))

    def cancel(self):
        self._retry_timer.stop()
        super().cancel()


def show_update_notice(window, result, install_callback=None):
    if not window.isVisible() or result.status != "available":
        return None
    dialog = QMessageBox(window)
    dialog.setWindowTitle("Game Archive Manager update")
    dialog.setText(f"A newer stable release ({result.version}) is available.")
    dialog.setInformativeText("View release notes or defer and continue using this version.")
    view = dialog.addButton("View release notes", QMessageBox.ButtonRole.ActionRole)
    install = None
    if install_callback is not None and result.authenticated_release is not None:
        dialog.setInformativeText("Download the authenticated update and install after GAM closes, or defer.")
        install = dialog.addButton("Download update", QMessageBox.ButtonRole.AcceptRole)
    dialog.addButton(QMessageBox.StandardButton.Close)
    dialog.setDefaultButton(QMessageBox.StandardButton.Close)
    def choose(button):
        if button is view:
            QDesktopServices.openUrl(QUrl(result.url))
        elif install is not None and button is install:
            install_callback(result.authenticated_release)
    dialog.buttonClicked.connect(choose)
    dialog.finished.connect(dialog.deleteLater)
    dialog.open()
    return dialog


def start_application_update_check(window, checker=None, *, edition="standard", install_callback=None, result_callback=None):
    """One background check after the workspace is visible; never blocks offline launch."""
    if checker is None:
        from .core.release_channel import BUNDLED_CHANNELS
        checker = SignedUpdateChecker(window, edition=edition, channel=BUNDLED_CHANNELS.get(edition))
    if result_callback is not None:
        checker.finished.connect(lambda result: result_callback(result, checker))
    if install_callback is None:
        checker.finished.connect(lambda result: show_update_notice(window, result))
    else:
        checker.finished.connect(lambda result: show_update_notice(window, result, install_callback))
    QApplication.instance().aboutToQuit.connect(checker.cancel)
    window.destroyed.connect(checker.cancel)
    def begin():
        try:
            checker.start()
        except (RuntimeError, OSError, ValueError):
            if isinstance(checker, SignedUpdateChecker):
                checker._complete(UpdateResult("unavailable", detail="update check could not start"))
            else:
                checker.cancel()
    QTimer.singleShot(0, begin)
    return checker


class StartupSplash(QSplashScreen):
    """Approved splash art with a live overlay inside its original progress track."""
    ready = Signal()

    def __init__(self):
        pixmap = QPixmap(str(ASSETS / "splash.png"))
        self._fallback = pixmap.isNull()
        if self._fallback:
            pixmap = QPixmap(880, 495)
            pixmap.fill(QColor("#030916"))
        screen = QApplication.primaryScreen()
        width = min(880, int(screen.availableGeometry().width() * .85)) if screen else 880
        height = min(495, int(screen.availableGeometry().height() * .85)) if screen else 495
        pixmap = pixmap.scaled(max(1, width), max(1, height),
                               Qt.AspectRatioMode.KeepAspectRatio,
                               Qt.TransformationMode.SmoothTransformation)
        super().__init__(pixmap)
        self._displayed = 0.0
        self._target = 0.0
        self._status = "Launching Game Archive Manager..."
        self._phase = 0.0
        self._ready_sent = False
        self._animation = QPropertyAnimation(self, b"displayedProgress", self)
        self._animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._animation.finished.connect(self._settled)
        self._shimmer = QTimer(self)
        self._shimmer.setInterval(33)
        self._shimmer.timeout.connect(self._tick)
        self._shimmer.start()

    @Property(float)
    def displayedProgress(self):
        return self._displayed

    @displayedProgress.setter
    def displayedProgress(self, value):
        self._displayed = max(self._displayed, min(self._target, float(value)))
        self.update()

    def set_stage(self, target: float, status: str):
        self._status = status
        target = max(self._target, min(100.0, float(target)))
        if target > self._target:
            self._animation.stop()
            self._target = target
            self._animation.setStartValue(self._displayed)
            self._animation.setEndValue(target)
            self._animation.setDuration(min(180, max(70, int((target - self._displayed) * 4))))
            self._animation.start()
        self.update()

    def _settled(self):
        if self._target == 100 and self._displayed == 100 and not self._ready_sent:
            self._ready_sent = True
            self.ready.emit()

    def _tick(self):
        self._phase = (self._phase + .025) % 1.0
        self.update()

    def stop(self):
        self._shimmer.stop()
        self._animation.stop()
        self.close()

    def mousePressEvent(self, event):
        # Do not accidentally dismiss the only startup status window.
        event.accept()

    def drawContents(self, painter: QPainter):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        # Fractions measured from the approved artwork; inset leaves its border intact.
        track = QRectF(w * .296, h * .797, w * .408, h * .019)
        if self._fallback:
            painter.setPen(QColor("#f2f6fc"))
            painter.setFont(QFont("Segoe UI", max(12, int(w * .033))))
            painter.drawText(QRectF(0, h * .37, w, h * .17),
                             Qt.AlignmentFlag.AlignCenter, "Game Archive Manager")
            painter.setPen(QColor("#9eb6c8"))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(track, track.height()/2, track.height()/2)
        if self._displayed > 0:
            fill = QRectF(track.x(), track.y(),
                          track.width() * self._displayed / 100, track.height())
            path = QPainterPath()
            path.addRoundedRect(fill, min(fill.width()/2, fill.height()/2), fill.height()/2)
            painter.fillPath(path, QColor("#00cce8"))
            painter.save()
            painter.setClipPath(path)
            center = track.x() + track.width() * self._phase
            span = max(1.0, track.width() * .14)
            gradient = QLinearGradient(center-span, 0, center+span, 0)
            gradient.setColorAt(0, QColor(180, 250, 255, 0))
            gradient.setColorAt(.5, QColor(210, 255, 255, 160))
            gradient.setColorAt(1, QColor(180, 250, 255, 0))
            painter.fillRect(track, gradient)
            painter.restore()
        painter.setPen(QColor("#c6d9e7"))
        painter.setFont(QFont("Segoe UI", max(8, int(w * .013))))
        painter.drawText(QRectF(w * .12, h * .835, w * .76, h * .075),
                         Qt.AlignmentFlag.AlignCenter, f"{self._status}  {int(self._displayed)}%")
        painter.restore()


class StartupController(QObject):
    """Drive actual completion checkpoints; network and GUI work overlap safely."""
    opened = Signal(object)
    failed = Signal(object)

    def __init__(self, app, window_factory, checker=None):
        super().__init__(app)
        self.app = app
        self.window_factory = window_factory
        self.checker = checker if checker is not None else UpdateChecker(self)
        self.splash = StartupSplash()
        self.window = None
        self.result = None
        self._started = False
        self._failed = False
        self._opening = False
        self._previous_quit = app.quitOnLastWindowClosed()
        self.checker.finished.connect(self._update_done)
        self.splash.ready.connect(self._open)
        self.app.aboutToQuit.connect(self.checker.cancel)

    def start(self):
        if self._started:
            return
        self._started = True
        self.app.setQuitOnLastWindowClosed(False)
        self.splash.show()
        self.splash.set_stage(15, "Loading application resources...")
        QTimer.singleShot(0, self._begin)

    def _begin(self):
        if self._failed:
            return
        self.splash.set_stage(15, "Preparing interface and checking for updates...")
        try:
            self.checker.start()
        except Exception:
            self._update_done(UpdateResult("unavailable"))
        QTimer.singleShot(0, self._build_window)

    def _build_window(self):
        if self._failed or self.window is not None:
            return
        try:
            self.window = self.window_factory()
        except Exception as exc:
            self._failed = True
            self.checker.cancel()
            self.splash.stop()
            self.app.setQuitOnLastWindowClosed(self._previous_quit)
            self.failed.emit(exc)
            return
        self._advance()

    def _update_done(self, result):
        if self._failed or self.result is not None:
            return
        self.result = result
        self._advance()

    def _advance(self):
        if self._failed:
            return
        if self.window is not None and self.result is not None:
            self.splash.set_stage(100, "Ready")
        elif self.window is not None:
            self.splash.set_stage(75, "Checking for updates...")
        elif self.result is not None:
            self.splash.set_stage(35, "Preparing interface...")

    def _open(self):
        if self._opening or self._failed or self.window is None or self.result is None:
            return
        self._opening = True
        self.window.show()
        self.splash.stop()
        self.app.setQuitOnLastWindowClosed(self._previous_quit)
        self.opened.emit(self.window)
        if self.result.status == "available":
            QTimer.singleShot(0, self._notify_update)

    def _notify_update(self):
        show_update_notice(self.window, self.result)
