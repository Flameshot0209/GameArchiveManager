"""Production Portable creation tab and post-shutdown progress."""
from dataclasses import dataclass
from pathlib import Path
from queue import Empty, Queue
from threading import Thread

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QWidget, QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
                               QFileDialog, QLineEdit, QRadioButton, QProgressBar)

from .core.portable_bootstrap import check_path
from .core.release_channel import BUNDLED_CHANNELS


@dataclass(frozen=True)
class CreationRequest:
    target: Path
    clone: bool


class PortableCreationPanel(QWidget):
    def __init__(self, session, parent=None):
        super().__init__(parent)
        self.session = session
        outer = QVBoxLayout(self)
        label = QLabel("Create a standalone Portable GAM, including the matching Standard setup executable. "
                       "Choose a new folder on your USB drive or other storage.")
        label.setWordWrap(True)
        outer.addWidget(label)
        row = QHBoxLayout()
        self.target = QLineEdit()
        self.target.setPlaceholderText("New Portable folder")
        browse = QPushButton("Browse...")
        browse.clicked.connect(self._browse)
        row.addWidget(self.target, 1)
        row.addWidget(browse)
        outer.addLayout(row)
        self.fresh = QRadioButton("Start with an empty library")
        self.clone = QRadioButton("Clone this library and its artwork")
        self.fresh.setChecked(True)
        outer.addWidget(self.fresh)
        outer.addWidget(self.clone)
        note = QLabel("Cloning preserves library entries, artwork and supported recovery history. "
                      "Your actual game files, pending jobs and computer-specific settings are not copied. "
                      "GAM closes normally before creation so the database is consistent. "
                      "An internet connection to the approved release channel is needed.")
        note.setWordWrap(True)
        outer.addWidget(note)
        row = QHBoxLayout()
        self.create = QPushButton("Create Portable and Close GAM")
        self.cancel = QPushButton("Cancel Pending Creation")
        self.cancel.setEnabled(False)
        self.create.clicked.connect(self._request)
        self.cancel.clicked.connect(self._cancel)
        row.addWidget(self.create)
        row.addWidget(self.cancel)
        row.addStretch()
        outer.addLayout(row)
        self.status = QLabel()
        self.status.setWordWrap(True)
        outer.addWidget(self.status)
        outer.addStretch()
        channel = BUNDLED_CHANNELS.get("portable")
        if channel is None or channel.github_repository is None:
            self.create.setEnabled(False)
            self.status.setText("Portable creation is unavailable until the authenticated release channel is configured.")

    def _browse(self):
        folder = QFileDialog.getExistingDirectory(self, "Select destination parent folder")
        if folder:
            self.target.setText(str(Path(folder) / "Game Archive Manager Portable"))

    def _request(self):
        try:
            path = Path(self.target.text().strip())
            if not path.is_absolute():
                raise ValueError("Choose an absolute path for the new Portable folder.")
            check_path(path.parent)
            if path.exists() or path.is_symlink():
                raise ValueError("Choose a new, unused Portable folder.")
            source = self.session.layout.root.parent
            if path == source or path in source.parents or source in path.parents:
                raise ValueError("Choose a folder separate from the Standard application data.")
            window = self.window()
            if not hasattr(window, "portable_creation_request"):
                raise ValueError("Portable creation requires the running Standard application.")
            if getattr(window, "library_sync_request", None) is not None:
                raise ValueError("Cancel pending library retrieval before creating Portable GAM.")
            window.portable_creation_request = CreationRequest(path, self.clone.isChecked())
            self.cancel.setEnabled(True)
            self.create.setEnabled(False)
            self.status.setText("Creation will start when GAM closes. If work is active, GAM will ask before stopping safely.")
            window.statusBar().showMessage(self.status.text())
            QTimer.singleShot(0, window.close)
        except (OSError, ValueError) as exc:
            self.status.setText(str(exc))

    def _cancel(self):
        self.window().portable_creation_request = None
        self.cancel.setEnabled(False)
        self.create.setEnabled(True)
        self.status.setText("Portable creation cancelled.")


def run_portable_creation(request, data_parent, *, runtime_root=None):
    """Run outside the source state lease, after normal workspace shutdown."""
    from . import __version__
    from .core.portable_companion import fetch_companion, create_portable
    from .library.application_theme import apply_application_theme
    from .startup import application_icon
    channel = BUNDLED_CHANNELS.get("portable")
    class CreationDialog(QDialog):
        def reject(self):
            if close.isEnabled():
                super().reject()
    dialog = CreationDialog()
    dialog.setWindowTitle("Create Portable Game Archive Manager")
    dialog.setWindowIcon(application_icon())
    dialog.resize(540, 190)
    layout = QVBoxLayout(dialog)
    label = QLabel("Retrieving authenticated Portable GAM and Standard setup. Please keep the destination connected.")
    label.setWordWrap(True)
    layout.addWidget(label)
    progress = QProgressBar()
    progress.setRange(0, 0)
    layout.addWidget(progress)
    close = QPushButton("Close")
    close.setEnabled(False)
    close.clicked.connect(dialog.accept)
    layout.addWidget(close)
    apply_application_theme(dialog)
    queue = Queue()
    def work():
        try:
            if channel is None:
                raise ValueError("Authenticated release channel is not configured.")
            if runtime_root is not None:
                root = check_path(runtime_root)
                if root == request.target or root in request.target.parents or request.target in root.parents:
                    raise ValueError("Choose a destination separate from the installed runtime.")
            companion = fetch_companion(channel, current=__version__)
            target = create_portable(request.target, companion, channel, current=__version__,
                                     source=data_parent if request.clone else None, confirmed=True)
            queue.put((target, None))
        except Exception as exc:
            queue.put((None, str(exc)))
    timer = QTimer(dialog)
    timer.setInterval(150)
    def tick():
        try:
            target, failure = queue.get_nowait()
        except Empty:
            return
        timer.stop()
        progress.setRange(0, 1)
        progress.setValue(0 if failure else 1)
        label.setText(("Portable creation could not finish. " + failure) if failure
                      else ("Portable GAM created at: " + str(target)))
        close.setEnabled(True)
    timer.timeout.connect(tick)
    thread = Thread(target=work, name="GAM Portable creator")
    thread.start()
    timer.start()
    # Refuse dialog closure while writing; a failed or interrupted creation
    # never publishes partial content to the requested destination.
    from PySide6.QtCore import QObject, QEvent
    class CloseGuard(QObject):
        def eventFilter(self, obj, event):
            if event.type() == QEvent.Type.Close and not close.isEnabled():
                event.ignore()
                return True
            return False
    guard = CloseGuard(dialog)
    dialog.installEventFilter(guard)
    dialog.exec()
    thread.join()
