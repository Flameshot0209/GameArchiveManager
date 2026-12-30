"""On-demand, asynchronous storage capacity display; no writer or polling."""
from PySide6.QtCore import QObject, Signal, QRunnable, QThreadPool, Qt
from PySide6.QtWidgets import QDialog, QVBoxLayout, QLabel, QPushButton


class _Result(QObject):
    done = Signal(object)


class _ReadCapacity(QRunnable):
    def __init__(self, gate, staging, destination, digital=None):
        super().__init__()
        self.gate, self.staging, self.destination = gate, staging, destination
        self.result = _Result()
        self.digital = digital

    def run(self):
        try:
            values = self.gate.report(self.staging,self.destination)
        except Exception as exc:
            values = str(exc)
        totals = None
        if self.digital is not None:
            try:
                totals = self.digital.storage_totals()
            except Exception as exc:
                totals = str(exc)
        self.result.done.emit((values,totals))


def _size(value):
    return f"{value / 1024**3:,.2f} GiB ({value:,} bytes)"


class StorageCapacityDialog(QDialog):
    def __init__(self, stages, parent=None, *, digital=None):
        super().__init__(parent)
        self.stages = stages
        self.digital = digital
        self.setWindowTitle("Storage Capacity")
        self.resize(580, 280)
        layout = QVBoxLayout(self)
        self.info = QLabel()
        self.info.setWordWrap(True)
        self.info.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.info,1)
        self.refresh_button = QPushButton("Refresh Capacity")
        self.refresh_button.clicked.connect(self.refresh)
        layout.addWidget(self.refresh_button)
        self._worker = None
        self.refresh()

    def refresh(self):
        if self._worker is not None:
            return
        self.info.setText("Reading selected storage volumes...")
        self.refresh_button.setEnabled(False)
        worker = _ReadCapacity(self.stages.capacity, self.stages.staging, self.stages.destination,self.digital)
        worker.result.done.connect(self._received)
        self._worker = worker
        QThreadPool.globalInstance().start(worker)

    def _received(self, result):
        rows,totals=result
        self._worker = None
        self.refresh_button.setEnabled(True)
        if isinstance(rows,str):
            self.info.setText("Capacity unavailable: " + rows)
            return
        text = []
        for row in rows:
            title = "Download staging" if row["role"] == "download" else "Extraction output"
            text.extend((title,row["path"]))
            if row["error"]:
                text.append("Unavailable: "+row["error"])
            else:
                text.extend(("Free: "+_size(row["free"]), "Active reservations: "+_size(row["reserved"]),
                             "Safety floor: "+_size(row["floor"]), "Available for new work: "+_size(row["available"])))
            text.append("")
        if len(rows)==2 and all(not r["error"] for r in rows) and rows[0]["volume"]==rows[1]["volume"]:
            text.append("Shared storage volume: do not add the two available-space values.")
        if isinstance(totals,dict):
            text.append(f"Recorded archive: {totals['versions']} versions, {totals['artifacts']} unique stored artifacts, {_size(totals['bytes'])}.")
            text.append("Shared files counted once; historical records, not a scan of current storage.")
        elif isinstance(totals,str):
            text.append("Recorded archive totals unavailable: " + totals)
        text.append("Snapshot only; capacity is checked again before each write.")
        self.info.setText("\n".join(text))
