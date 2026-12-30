"""Nonblocking signed update download; the application exits normally before applying."""
from __future__ import annotations

from pathlib import Path
from queue import Empty, Queue
from threading import Thread

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QMessageBox

from .core.portable_bootstrap import check_path
from .core.release_channel import BUNDLED_CHANNELS
from .core.signed_updates import stage_release


class UpdateDownload(QObject):
    def __init__(self, window, root, edition):
        super().__init__(window)
        self.window = window
        self.root = check_path(root)
        self.edition = edition
        self.channel = BUNDLED_CHANNELS.get(edition)
        self._queue = Queue()
        self._started = False
        self.payload = None
        self._timer = QTimer(self)
        self._timer.setInterval(200)
        self._timer.timeout.connect(self._check)

    def begin(self, release):
        if self._started or self.channel is None:
            return
        self._started = True
        self.window.statusBar().showMessage("Downloading authenticated update. You may continue using GAM.")
        channel, edition, root, queue = self.channel, self.edition, self.root, self._queue
        def run():
            from . import __version__
            try:
                directory = root / "GAM-update-staging"
                directory.mkdir(exist_ok=True)
                check_path(directory)
                path = stage_release(directory, release, public_key=channel.public_key,
                                     current=__version__, edition=edition, permits=channel.permits_asset,
                                     open_source=channel.open_asset, confirmed=True)
                queue.put((path, None))
            except Exception as exc:
                queue.put((None, str(exc)))
        Thread(target=run, name="GAM signed update download", daemon=True).start()
        self._timer.start()

    def _check(self):
        try:
            payload, error = self._queue.get_nowait()
        except Empty:
            return
        self._timer.stop()
        if error:
            self._started = False
            self.window.statusBar().showMessage("Update download unavailable; current version is unchanged.", 10000)
        else:
            self.payload = payload
            self.window.statusBar().showMessage("Update verified. It will install after GAM closes normally.")
            notice = QMessageBox(self.window)
            notice.setWindowTitle("Game Archive Manager update")
            notice.setText("The authenticated update is ready.")
            notice.setInformativeText("It will install when you close GAM normally. Current tasks can finish safely.")
            notice.setStandardButtons(QMessageBox.StandardButton.Ok)
            notice.finished.connect(notice.deleteLater)
            notice.open()
