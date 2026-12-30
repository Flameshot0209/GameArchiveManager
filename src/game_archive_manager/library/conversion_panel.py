"""Local, owner-reviewed derivation workflow; never changes archive identity."""
from pathlib import Path
from PySide6.QtWidgets import (QWidget,QVBoxLayout,QHBoxLayout,QLabel,QPushButton,
    QFileDialog,QLineEdit,QComboBox,QPlainTextEdit,QMessageBox)
from .archive_migration_panel import _Job
from .conversion import load_profile,eligible,review,convert


class ConversionPanel(QWidget):
    def __init__(self,session,parent=None):
        super().__init__(parent)
        self.setWindowTitle("Convert Verified Archive")
        self.session=session
        self.profile=None
        self._job=None
        self._plan=None
        layout=QVBoxLayout(self)
        row=QHBoxLayout();layout.addLayout(row)
        self.choose=QPushButton("Choose Profile...")
        self.choose.clicked.connect(self._choose)
        self.profile_label=QLabel("No approved profile selected")
        row.addWidget(self.choose);row.addWidget(self.profile_label,1)
        row=QHBoxLayout();layout.addLayout(row)
        self.search=QLineEdit();self.search.setPlaceholderText("Filter verified games...")
        self.search.textChanged.connect(self._populate)
        self.games=QComboBox();self.games.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.games.setMinimumContentsLength(12)
        row.addWidget(self.search,1);row.addWidget(self.games,2)
        row=QHBoxLayout();layout.addLayout(row)
        self.folder=QLineEdit();self.folder.setPlaceholderText("Separate destination folder")
        self.browse=QPushButton("Browse...")
        self.browse.clicked.connect(self._browse)
        self.name=QLineEdit();self.name.setPlaceholderText("New file.cia")
        row.addWidget(self.folder,2);row.addWidget(self.browse);row.addWidget(self.name,1)
        self.expected=QLineEdit();self.expected.setPlaceholderText("Independent expected output SHA-256 (optional)")
        layout.addWidget(self.expected)
        self.details=QPlainTextEdit();self.details.setReadOnly(True)
        self.details.setPlainText("Choose an owner-approved conversion profile and a verified archive. An approved managed converter runs as trusted local code. The original is retained; results without independent expected hashes are not verified.")
        layout.addWidget(self.details,1)
        row=QHBoxLayout();layout.addLayout(row)
        self.review_button=QPushButton("Review");self.review_button.clicked.connect(self._review)
        self.run_button=QPushButton("Convert");self.run_button.clicked.connect(self._run)
        self.cancel_button=QPushButton("Stop");self.cancel_button.clicked.connect(self._stop)
        row.addWidget(self.review_button);row.addWidget(self.run_button);row.addWidget(self.cancel_button);row.addStretch(1)
        self.status=QLabel();self.status.setWordWrap(True);layout.addWidget(self.status)
        for edit in (self.folder,self.name,self.expected):
            edit.textChanged.connect(self._invalidate)
        self.games.currentIndexChanged.connect(self._invalidate)
        self._state()

    def _state(self):
        idle=self._job is None
        for item in (self.choose,self.search,self.games,self.folder,self.browse,self.name,self.expected):
            item.setEnabled(idle)
        self.review_button.setEnabled(idle and self.profile is not None and self.games.currentIndex()>=0)
        self.run_button.setEnabled(idle and self._plan is not None)
        self.cancel_button.setEnabled(not idle)

    def _invalidate(self,*_):
        self._plan=None
        self._state()

    def _choose(self):
        path,_=QFileDialog.getOpenFileName(self,"Approved conversion profile","","JSON (*.json)")
        if not path:return
        try:
            self.profile=load_profile(path)
            self.profile_label.setText(self.profile.name+" ("+self.profile.platform+")")
            self._populate()
            self.status.clear()
        except Exception as exc:
            self.profile=None;self.profile_label.setText("No approved profile selected")
            self._populate();self.status.setText(str(exc))

    def _populate(self,*_):
        old=self.games.currentData();self.games.clear()
        query=self.search.text().casefold().strip()
        if self.profile:
            try:
                for row in eligible(self.session,self.profile):
                    title=row["title"]+" ? "+Path(row["file_path"]).name
                    if query in title.casefold():
                        self.games.addItem(title,row["version_id"])
            except Exception as exc:self.status.setText(str(exc))
        index=self.games.findData(old)
        if index>=0:self.games.setCurrentIndex(index)
        self._invalidate()

    def _browse(self):
        path=QFileDialog.getExistingDirectory(self,"Separate destination folder",self.folder.text())
        if path:self.folder.setText(path)

    def _review(self):
        self._invalidate()
        try:
            self._plan=review(self.session,self.profile,self.games.currentData(),self.folder.text(),self.name.text(),
                expected_sha256=self.expected.text().strip().lower() or None)
            p=self._plan
            self.details.setPlainText("Trusted local executable: "+p.tool.observed_path+"\nSHA-256: "+p.profile.tool_sha256+
                "\nProvenance: "+p.profile.provenance+"\nFlags: "+" ".join(p.profile.arguments)+
                "\nOriginal: "+p.source.observed_path+"\nDerived output: "+str(Path(p.target.path)/p.filename)+
                "\nExpected SHA-256: "+(p.expected_sha256 or "Not supplied; output will not be independently verified.")+
                "\nNo changes to the registered archive. Only approve executable code you trust.")
            self.status.setText("Review exact executable, flags and paths before converting.")
        except Exception as exc:self.status.setText(str(exc))
        self._state()

    def _run(self):
        plan=self._plan
        if plan is None or self._job:return
        if QMessageBox.question(self,"Run trusted converter?","Run the exact reviewed locally managed executable? It has normal user-level access. Keep the original archive unchanged.",QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:return
        self._plan=None
        self._job=_Job(lambda cancel,progress:convert(self.session,plan,confirmed=True,cancelled=cancel,progress=progress),self)
        self._job.progress.connect(self.status.setText)
        self._job.finished.connect(self._finished);self._state();self._job.start()

    def _stop(self):
        if self._job:
            self._job.cancelled.set();self.status.setText("Stopping safely; working evidence will be retained.")

    def _finished(self):
        job=self._job
        if job.error:self.status.setText(job.error)
        else:
            path,digest,independent,evidence,cleanup=job.result
            self.details.setPlainText("Derived output: "+path+"\nSHA-256: "+digest+
                "\nIndependent verification: "+("matched" if independent else "not supplied")+
                "\nEvidence: "+evidence+("\nRetained work: "+"; ".join(cleanup) if cleanup else ""))
            self.status.setText("Conversion completed. Original archive and library registration unchanged.")
        self._job=None;job.deleteLater();self._state()

    def closeEvent(self,event):
        if self._job:self._stop();event.ignore();return
        super().closeEvent(event)
