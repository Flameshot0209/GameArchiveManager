"""Explicit legacy partial cleanup with persistent reviewed receipts."""
from pathlib import Path
from threading import Event
from contextlib import closing
from PySide6.QtCore import QThread,Signal,Qt
from PySide6.QtWidgets import (QWidget,QVBoxLayout,QHBoxLayout,QFormLayout,QLabel,QLineEdit,
    QComboBox,QPushButton,QFileDialog,QMessageBox,QPlainTextEdit)
from .legacy_cleanup import eligible,review_partial,cleanup,receipts
from .workspace_tabs import compact_button


class _Job(QThread):
    progress=Signal(str)
    def __init__(self,mode,operation,parent):
        super().__init__(parent);self.mode=mode;self.operation=operation
        self.cancelled=Event();self.result=None;self.error=None
    def run(self):
        try:self.result=self.operation(self.cancelled.is_set,self.progress.emit)
        except Exception as exc:self.error=str(exc)


class LegacyCleanupPanel(QWidget):
    def __init__(self,session,on_changed,parent=None):
        super().__init__(parent)
        self.session=session;self.on_changed=on_changed
        self._job=None;self._reviewed=None
        outer=QVBoxLayout(self)
        notice=QLabel("Legacy partial cleanup ? only abandoned incomplete downloads with independently recorded "
                      "source URL, exact bytes, SHA-256 and provenance. GAM never guesses by filename or scans/deletes automatically. "
                      "An authorized replacement is queued before deletion; workers do not start automatically.")
        notice.setWordWrap(True);outer.addWidget(notice)
        row=QHBoxLayout();self.platform=QComboBox()
        with closing(session.digital._connect()) as db:
            self.platform.addItems([r[0] for r in db.execute("SELECT DISTINCT platform FROM game_versions ORDER BY platform")])
        self.search=QLineEdit();self.search.setPlaceholderText("Filter pending titles")
        row.addWidget(self.platform);row.addWidget(self.search,1);outer.addLayout(row)
        self.version=QComboBox();outer.addWidget(self.version)
        self.authorized=QLabel();self.authorized.setTextFormat(Qt.TextFormat.PlainText);self.authorized.setWordWrap(True);outer.addWidget(self.authorized)
        row=QHBoxLayout()
        self.path=QLineEdit();self.path.setReadOnly(True);self.path.setPlaceholderText("Select exact abandoned partial")
        self.choose=compact_button(QPushButton("Choose Partial..."))
        row.addWidget(self.choose);row.addWidget(self.path,1);outer.addLayout(row)
        form=QFormLayout()
        self.previous_url=QLineEdit();self.previous_url.setPlaceholderText("Source URL from previous download record")
        self.previous_size=QLineEdit();self.previous_size.setPlaceholderText("Exact partial bytes from previous record")
        self.previous_hash=QLineEdit();self.previous_hash.setPlaceholderText("Previously recorded partial SHA-256")
        self.provenance=QLineEdit();self.provenance.setPlaceholderText("Where the prior evidence came from; why abandoned")
        for name,field in (("Prior URL",self.previous_url),("Partial bytes",self.previous_size),
                           ("Partial SHA-256",self.previous_hash),("Provenance",self.provenance)):
            form.addRow(name,field)
        outer.addLayout(form)
        row=QHBoxLayout()
        self.review=compact_button(QPushButton("Verify Evidence"))
        self.delete=compact_button(QPushButton("Delete Partial & Queue Replacement"))
        self.cancel=compact_button(QPushButton("Stop"))
        for widget in (self.review,self.delete,self.cancel):row.addWidget(widget)
        row.addStretch(1);outer.addLayout(row)
        self.status=QLabel();self.status.setWordWrap(True);self.status.setTextFormat(Qt.TextFormat.PlainText);outer.addWidget(self.status)
        self.history=QPlainTextEdit();self.history.setReadOnly(True);outer.addWidget(self.history,1)
        self.platform.currentTextChanged.connect(self._targets)
        self.search.textChanged.connect(self._targets)
        self.version.currentIndexChanged.connect(self._invalidate)
        for field in (self.path,self.previous_url,self.previous_size,self.previous_hash,self.provenance):
            field.textChanged.connect(self._invalidate)
        self.choose.clicked.connect(self._choose);self.review.clicked.connect(self._review)
        self.delete.clicked.connect(self._delete);self.cancel.clicked.connect(self._cancel)
        self._targets();self._history()
    def _targets(self,*args):
        if self._job:return
        self._reviewed=None;self.version.blockSignals(True);self.version.clear()
        try:
            word=self.search.text().casefold()
            for release in eligible(self.session,self.platform.currentText()):
                if word in (release.title+" "+release.edition).casefold():
                    self.version.addItem(release.title+(" ? "+release.edition if release.edition else ""),release)
        except (OSError,ValueError,RuntimeError) as exc:self.status.setText(str(exc))
        finally:self.version.blockSignals(False)
        self._invalidate()
    def _invalidate(self,*args):
        self._reviewed=None
        release=self.version.currentData()
        self.authorized.setText(f"Authorized replacement: {release.url} | {release.expected_download_bytes:,} bytes"
                                if release else "No eligible pending release has an authorized source, full size and SHA-256.")
        self._controls()
    def _controls(self):
        busy=self._job is not None
        for w in (self.platform,self.search,self.version,self.choose,self.previous_url,
                  self.previous_size,self.previous_hash,self.provenance):w.setEnabled(not busy)
        self.review.setEnabled(not busy and self.version.currentData() is not None and all(
            f.text().strip() for f in (self.path,self.previous_url,self.previous_size,self.previous_hash,self.provenance)))
        self.delete.setEnabled(not busy and self._reviewed is not None)
        self.cancel.setEnabled(busy)
    def _choose(self):
        path,_=QFileDialog.getOpenFileName(self,"Select abandoned partial","","Partial downloads (*.part *.crdownload *.download *.partial)")
        if path:self.path.setText(str(Path(path)))
    def _launch(self,mode,operation):
        self._job=_Job(mode,operation,self);self._job.progress.connect(self.status.setText)
        self._job.finished.connect(self._finished);self._controls();self._job.start()
    def _review(self):
        if self._job or self.version.currentData() is None:return
        try:size=int(self.previous_size.text())
        except ValueError:self.status.setText("Enter the exact previously recorded byte count.");return
        release=self.version.currentData();path=self.path.text()
        url=self.previous_url.text().strip();digest=self.previous_hash.text().strip();reason=self.provenance.text().strip()
        if QMessageBox.question(self,"Verify prior download evidence",
            "Confirm the URL, bytes and digest came from a reliable previous-download record, and this exact file is abandoned. "
            "GAM will read the file without deleting it.",
            QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:return
        self._reviewed=None
        self._launch("review",lambda cancel,progress:review_partial(self.session,release.platform,release.version_id,path,
            previous_url=url,previous_size=size,previous_sha256=digest,provenance=reason,confirmed=True,
            cancelled=cancel,progress=lambda done,total:progress(f"Verifying {done:,} / {total:,} bytes")))
    def _delete(self):
        reviewed=self._reviewed
        if self._job or reviewed is None:return
        if QMessageBox.question(self,"Permanently delete this abandoned partial?",
            f"Delete only {reviewed.candidate.observed_path} ({reviewed.candidate.size_bytes:,} bytes)?\\n"
            f"SHA-256: {reviewed.digest}\\nQueue exact replacement: {reviewed.title} ({reviewed.platform}). "
            "No other files will be removed.",
            QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:return
        self._launch("delete",lambda cancel,progress:cleanup(self.session,reviewed,confirmed=True,cancelled=cancel,
                     progress=lambda done,total:progress(f"Revalidating {done:,} / {total:,} bytes")))
    def _cancel(self):
        if self._job:self._job.cancelled.set();self.status.setText("Stopping at the next safe checkpoint.")
    def _history(self):
        try:
            rows=receipts(self.session.layout)
            self.history.setPlainText("\\n\\n".join(
                f"{record['title']} ? {status}\\n{record['path']}\\nReplacement job: {job_id or 'not queued'}"
                for record,job_id,status,_,_ in rows) if rows else "No approved legacy cleanup receipts.")
        except (OSError,ValueError,TypeError) as exc:self.history.setPlainText("Cleanup receipts unavailable: "+str(exc))
    def _finished(self):
        job,self._job=self._job,None
        if job.error:self.status.setText("Not completed: "+job.error)
        elif job.mode=="review":
            self._reviewed=job.result
            self.status.setText("Exact partial evidence verified. Review the permanent-deletion confirmation before proceeding.")
        else:
            self._reviewed=None
            self.status.setText("Exact partial deleted and replacement queued. Start acquisition when ready.")
        if job.mode=="delete":
            self._history()
            try:self.on_changed()
            except Exception as exc:self.status.setText(self.status.text()+" Library refresh failed: "+str(exc))
        job.deleteLater();self._controls()
    def closeEvent(self,event):
        if self._job:self._cancel();event.ignore();return
        super().closeEvent(event)
