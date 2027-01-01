"""Production Library retrieval tab and shutdown-safe synchronization progress."""
from dataclasses import dataclass
from pathlib import Path
from queue import Queue, Empty
from threading import Thread
import os

from PySide6.QtCore import QObject, QEvent, QTimer
from PySide6.QtWidgets import (QWidget, QDialog, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
                               QFileDialog, QLineEdit, QProgressBar, QMessageBox)

from .core.portable_bootstrap import check_path


@dataclass(frozen=True)
class SyncRequest:
    source: Path
    source_mode: str
    target_mode: str


class LibrarySyncPanel(QWidget):
    def __init__(self, session, parent=None):
        super().__init__(parent)
        self.session=session
        target=session.layout.mode
        self.source_mode="portable" if target=="standard" else "standard"
        parent_label=("Portable GAM folder (containing GAM-data)" if target=="standard"
                      else "Standard GAM application data folder (containing GAM-data)")
        outer=QVBoxLayout(self)
        title=QLabel("Retrieve Library from "+self.source_mode.title()+" GAM")
        outer.addWidget(title)
        note=QLabel("The other edition must be closed. GAM retrieves library entries and cover history "
                    "by combining exact matching entries and adding missing records. "
                    "Your existing files, local queue history and computer settings are preserved. "
                    "A verified copy of the previous library is retained. Conflicting changes are never overwritten.")
        note.setWordWrap(True)
        outer.addWidget(note)
        row=QHBoxLayout()
        self.source=QLineEdit()
        self.source.setPlaceholderText(parent_label)
        if self.source_mode=="standard" and os.environ.get("APPDATA"):
            self.source.setText(str(Path(os.environ["APPDATA"])/"Game Archive Manager"))
        browse=QPushButton("Browse...")
        browse.clicked.connect(self._browse)
        row.addWidget(self.source,1)
        row.addWidget(browse)
        outer.addLayout(row)
        row=QHBoxLayout()
        self.retrieve=QPushButton("Retrieve Library and Close GAM")
        self.retrieve.clicked.connect(self._request)
        self.cancel=QPushButton("Cancel Pending Retrieval")
        self.cancel.setEnabled(False)
        self.cancel.clicked.connect(self._cancel)
        row.addWidget(self.retrieve)
        row.addWidget(self.cancel)
        row.addStretch()
        outer.addLayout(row)
        self.status=QLabel()
        self.status.setWordWrap(True)
        outer.addWidget(self.status)
        outer.addStretch()

    def _browse(self):
        selected=QFileDialog.getExistingDirectory(self,"Choose the other GAM edition's folder",self.source.text())
        if selected:
            self.source.setText(selected)

    def _request(self):
        try:
            source=Path(self.source.text().strip())
            if not source.is_absolute():
                raise ValueError("Choose an absolute folder path.")
            if source.name.casefold()=="gam-data":
                source=source.parent
            source=check_path(source)
            target=self.session.layout.root.parent
            if source==target or source in target.parents or target in source.parents:
                raise ValueError("Choose a separate opposite edition.")
            check_path(source/"GAM-data"/"layout.json",file=True)
            window=self.window()
            if not hasattr(window,"library_sync_request"):
                raise ValueError("Retrieval requires the real GAM workspace.")
            if window.portable_creation_request is not None:
                raise ValueError("Cancel pending Portable creation before requesting retrieval.")
            yes=QMessageBox.StandardButton.Yes
            if QMessageBox.question(self,"Retrieve Library?",
                "GAM will close and verify both editions before retrieving the other library. "
                "Conflicting identities, evidence or protected local work stop retrieval without changing your library. "
                "If successful, the preceding library and artwork will be retained. Continue?",
                yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=yes:
                return
            window.library_sync_request=SyncRequest(source,self.source_mode,self.session.layout.mode)
            self.retrieve.setEnabled(False)
            self.cancel.setEnabled(True)
            self.status.setText("Retrieval starts after GAM closes. If work is active, GAM will ask before stopping safely.")
            window.statusBar().showMessage(self.status.text())
            QTimer.singleShot(0,window.close)
        except (OSError,ValueError) as exc:
            self.status.setText(str(exc))

    def _cancel(self):
        self.window().library_sync_request=None
        self.retrieve.setEnabled(True)
        self.cancel.setEnabled(False)
        self.status.setText("Library retrieval cancelled.")


def run_library_sync(request, target):
    """Both application state leases are acquired only after normal shutdown."""
    from .core.library_sync import pull_library
    from .library.application_theme import apply_application_theme
    from .startup import application_icon
    class SyncDialog(QDialog):
        def reject(self):
            if close.isEnabled():
                super().reject()
    dialog=SyncDialog()
    dialog.setWindowTitle("Retrieve GAM Library")
    dialog.setWindowIcon(application_icon())
    dialog.resize(590,230)
    outer=QVBoxLayout(dialog)
    status=QLabel("Verifying both libraries and preparing synchronization. Keep the source device connected until finished.")
    status.setWordWrap(True)
    outer.addWidget(status)
    progress=QProgressBar()
    progress.setRange(0,0)
    outer.addWidget(progress)
    close=QPushButton("Close")
    close.setEnabled(False)
    close.clicked.connect(dialog.accept)
    outer.addWidget(close)
    apply_application_theme(dialog)
    queue=Queue()
    def work():
        try:
            outcome,backup=pull_library(request.source,request.source_mode,target,request.target_mode,confirmed=True,merge=True)
            queue.put((outcome,backup,None))
        except Exception as exc:
            queue.put((None,None,str(exc)))
    descriptions={
        "same":"Both libraries already match. No changes were necessary.",
        "target-newer":"The current library has newer changes. Retrieve from this edition on the other device instead.",
        "unrelated":"These libraries lack a verified common copy. No changes were made. Create a related clone before retrieving.",
        "conflict":"Both libraries changed independently. No changes were made. Keep both copies and review the differences before synchronizing."
    }
    timer=QTimer(dialog)
    timer.setInterval(150)
    def tick():
        try:
            outcome,backup,error=queue.get_nowait()
        except Empty:
            return
        timer.stop()
        progress.setRange(0,1)
        progress.setValue(0 if error or outcome in ("conflict","unrelated","target-newer") else 1)
        if error:
            text="Library retrieval could not finish: "+error
        elif outcome in ("updated","merged"):
            text="Library and artwork combined successfully. Prior library retained at: "+str(backup)
        else:
            text=descriptions[outcome]
        status.setText(text+" Reopen GAM to continue.")
        close.setEnabled(True)
    timer.timeout.connect(tick)
    class CloseGuard(QObject):
        def eventFilter(self,obj,event):
            if event.type()==QEvent.Type.Close and not close.isEnabled():
                event.ignore()
                return True
            return False
    guard=CloseGuard(dialog)
    dialog.installEventFilter(guard)
    worker=Thread(target=work,name="GAM cross-edition synchronization")
    worker.start()
    timer.start()
    dialog.exec()
    worker.join()
