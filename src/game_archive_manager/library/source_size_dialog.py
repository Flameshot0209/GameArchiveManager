"""Explicit, cancellable authorized metadata sampling; never downloads game bytes."""
from threading import Event
from PySide6.QtCore import QObject, Signal, QRunnable, QThreadPool
from PySide6.QtWidgets import QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QTableWidget, QTableWidgetItem, QHeaderView


def format_size(size):
    return "Unknown" if size is None else f"{size:,} B | {size/10**9:.3f} GB | {size/2**30:.3f} GiB"


def verify_sizes(releases, probe, maximum, stop, report, delay=1):
    """Sequential HEAD requests only, once per unique URL, with no idle activity."""
    observed = {}
    for index, release in enumerate(releases):
        if stop.is_set():
            break
        if release.url not in observed:
            if observed and stop.wait(delay):
                break
            try:
                size = probe(release.url, max_bytes=maximum)
                if size is not None and (type(size) is not int or not 0 < size <= maximum):
                    raise ValueError("Invalid origin size")
                observed[release.url] = (size, "")
            except Exception as exc:
                observed[release.url] = (None, str(exc))
        size, error = observed[release.url]
        expected = release.expected_download_bytes
        status = ("Unavailable: " + error if error else "Unknown (HEAD unavailable)" if size is None
                  else "Size mismatch" if expected is not None and size != expected
                  else "Matches catalog" if expected is not None else "Origin reports size")
        report(index, size, status)


class _Signals(QObject):
    row = Signal(int, object, str)
    done = Signal()


class _Probe(QRunnable):
    def __init__(self, releases, probe, maximum):
        super().__init__()
        self.releases, self.probe, self.maximum = releases, probe, maximum
        self.cancel = Event()
        self.signals = _Signals()

    def run(self):
        try:
            verify_sizes(self.releases, self.probe, self.maximum, self.cancel, self.signals.row.emit)
        finally:
            self.signals.done.emit()


class SourceSizeDialog(QDialog):
    def __init__(self, releases, probe, maximum, parent=None):
        super().__init__(parent)
        self.releases = tuple(releases)
        self.probe, self.maximum = probe, maximum
        self.worker = None
        self.setWindowTitle("Authorized source sizes")
        self.resize(850, 420)
        layout = QVBoxLayout(self)
        label = QLabel("Only exact permitted releases for this console. HEAD metadata is not a verified game file. GB is decimal; GiB is binary.")
        label.setWordWrap(True)
        layout.addWidget(label)
        self.table = QTableWidget(len(self.releases), 5)
        self.table.setHorizontalHeaderLabels(("Game", "Catalog download", "Origin download", "Expected extracted", "Result"))
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        for i, release in enumerate(self.releases):
            for j, value in enumerate((release.package_name or release.title, format_size(release.expected_download_bytes),
                                       "Not checked", format_size(release.expected_extracted_bytes), "Not checked")):
                self.table.setItem(i,j,QTableWidgetItem(value))
        layout.addWidget(self.table)
        controls = QHBoxLayout()
        self.check = QPushButton("Check permitted sizes")
        self.stop = QPushButton("Stop after current")
        self.close_button = QPushButton("Close")
        self.check.clicked.connect(self.start)
        self.stop.clicked.connect(self.stop_after_current)
        self.close_button.clicked.connect(self.reject)
        self.stop.setEnabled(False)
        self.check.setEnabled(bool(self.releases) and callable(probe))
        for widget in (self.check,self.stop,self.close_button):
            controls.addWidget(widget)
        layout.addLayout(controls)

    def start(self):
        if self.worker is not None or not callable(self.probe) or not self.releases:
            return
        for i in range(len(self.releases)):
            self.table.item(i,2).setText("Not checked")
            self.table.item(i,4).setText("Not checked")
        self.worker = _Probe(self.releases,self.probe,self.maximum)
        self.worker.signals.row.connect(self.received)
        self.worker.signals.done.connect(self.finished_probe)
        self.check.setEnabled(False)
        self.stop.setEnabled(True)
        self.close_button.setEnabled(False)
        QThreadPool.globalInstance().start(self.worker)

    def received(self,index,size,status):
        self.table.item(index,2).setText(format_size(size))
        self.table.item(index,4).setText(status)

    def stop_after_current(self):
        if self.worker is not None:
            self.worker.cancel.set()
            self.stop.setEnabled(False)

    def finished_probe(self):
        self.worker = None
        self.check.setEnabled(True)
        self.close_button.setEnabled(True)
        self.stop.setEnabled(False)

    def reject(self):
        if self.worker is not None:
            self.stop_after_current()
            return
        super().reject()

    def closeEvent(self,event):
        if self.worker is not None:
            self.stop_after_current()
            event.ignore()
            return
        super().closeEvent(event)
