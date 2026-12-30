"""Review and prepare local authorized device media without destructive actions."""
from PySide6.QtWidgets import (QWidget,QVBoxLayout,QHBoxLayout,QLabel,QPushButton,
    QFileDialog,QLineEdit,QPlainTextEdit,QMessageBox,QCheckBox)
from .archive_migration_panel import _Job
from .media_setup import load_profile,review,prepare


class MediaSetupPanel(QWidget):
    def __init__(self,session,parent=None):
        super().__init__(parent)
        self.setWindowTitle("Prepare Console Media")
        self.session=session;self.profile=None;self._plan=None;self._job=None;self._mode=None
        outer=QVBoxLayout(self)
        self.profile_label=QLabel("No approved profile selected")
        self.profile_label.setWordWrap(True)
        self.choose_profile=QPushButton("Choose Profile...")
        self.choose_profile.clicked.connect(self._choose_profile)
        row=QHBoxLayout();row.addWidget(self.choose_profile);row.addWidget(self.profile_label,1);outer.addLayout(row)
        self.source=QLineEdit();self.source.setPlaceholderText("Folder containing authorized local artifacts")
        self.target=QLineEdit();self.target.setPlaceholderText("Existing media or staging folder")
        self.source_choose=QPushButton("Source...")
        self.target_choose=QPushButton("Destination...")
        for button,field in ((self.source_choose,self.source),(self.target_choose,self.target)):
            field.setReadOnly(True)
            row=QHBoxLayout();row.addWidget(button);row.addWidget(field,1);outer.addLayout(row)
            button.clicked.connect(lambda _=False,f=field:self._folder(f))
            field.textChanged.connect(self._invalidate)
        self.authorized=QCheckBox("I have authority to copy these exact artifacts to the selected media.")
        self.authorized.toggled.connect(self._invalidate);outer.addWidget(self.authorized)
        self.details=QPlainTextEdit();self.details.setReadOnly(True);outer.addWidget(self.details,1)
        self.details.setPlainText("Choose a profile for the exact console/model with approved artifact SHA-256 hashes. "
            "GAM will check the selected filesystem, capacity, paths and file contents. "
            "It will not format media, install firmware, execute artifacts, overwrite files or claim console-side compatibility.")
        row=QHBoxLayout();outer.addLayout(row)
        self.review_button=QPushButton("Review");self.review_button.clicked.connect(self._review)
        self.run_button=QPushButton("Prepare Media");self.run_button.clicked.connect(self._run)
        self.stop_button=QPushButton("Stop");self.stop_button.clicked.connect(self._stop)
        row.addWidget(self.review_button);row.addWidget(self.run_button);row.addWidget(self.stop_button);row.addStretch()
        self.status=QLabel();self.status.setWordWrap(True);outer.addWidget(self.status)
        self._state()

    def _state(self):
        idle=self._job is None
        for item in (self.choose_profile,self.source_choose,self.target_choose,self.authorized):
            item.setEnabled(idle)
        self.review_button.setEnabled(idle and self.profile is not None and bool(self.source.text()) and bool(self.target.text()) and self.authorized.isChecked())
        self.run_button.setEnabled(idle and self._plan is not None)
        self.stop_button.setEnabled(not idle)

    def _invalidate(self,*_):
        self._plan=None;self._state()

    def _choose_profile(self):
        path,_=QFileDialog.getOpenFileName(self,"Authorized media profile","","JSON (*.json)")
        if not path:return
        try:
            self.profile=load_profile(path)
            self.profile_label.setText(self.profile.console+" / "+self.profile.model)
            self.details.setPlainText("Provenance: "+self.profile.provenance+"\nCompatible filesystems: "+", ".join(self.profile.filesystems)+
                "\nArtifacts: "+str(len(self.profile.artifacts)))
            self.status.clear()
        except Exception as exc:
            self.profile=None;self.profile_label.setText("No approved profile selected");self.status.setText(str(exc))
        self.authorized.setChecked(False);self._invalidate()

    def _folder(self,field):
        path=QFileDialog.getExistingDirectory(self,"Select existing folder",field.text())
        if path:
            field.setText(path);self.authorized.setChecked(False)

    def _launch(self,mode,operation):
        self._mode=mode;self._job=_Job(operation,self)
        self._job.progress.connect(self.status.setText)
        self._job.finished.connect(self._finished);self._state();self._job.start()

    def _review(self):
        if not self.review_button.isEnabled():return
        self._plan=None
        profile=self.profile;src=self.source.text();dst=self.target.text()
        self._launch("review",lambda cancel,progress:review(self.session,profile,src,dst,authorized=True,cancelled=cancel,progress=progress))

    def _run(self):
        plan=self._plan
        if plan is None or self._job:return
        if QMessageBox.question(self,"Prepare selected media?",
            "Copy exactly the reviewed files to the selected folder? Existing matching files are reused. No existing file is overwritten. Confirm the physical device and model yourself.",
            QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:return
        self._plan=None
        self._launch("prepare",lambda cancel,progress:prepare(self.session,plan,confirmed=True,cancelled=cancel,progress=progress))

    def _stop(self):
        if self._job:
            self._job.cancelled.set();self.status.setText("Stopping safely; verified completed files can be reused after review.")

    def _finished(self):
        job=self._job
        if job.error:self.status.setText(job.error+" ? review again before retrying.")
        elif self._mode=="review":
            plan=job.result;self._plan=plan
            lines=[plan.profile.console+" / "+plan.profile.model,
                "Provenance: "+plan.profile.provenance,
                "Source: "+plan.source.path,"Target: "+plan.target.path,
                "Volume: "+plan.target.volume_id,"Filesystem: "+plan.filesystem,
                "Additional bytes: "+str(plan.bytes_needed),"",
                "This is a file preparation check, not console-side installation or compatibility validation.",""]
            for row in plan.entries:
                a=row.artifact;lines.append(("Reuse verified: " if row.existing else "Copy: ")+a.target+
                    "\n  Source: "+a.source+"; "+str(a.size)+" bytes; SHA-256 "+a.sha256)
            self.details.setPlainText("\n".join(lines));self.status.setText("Review complete. Verify the selected physical device before preparing.")
        else:
            self.details.setPlainText("Prepared and verified exact files:\n"+"\n".join(job.result)+
                "\n\nNo console-side installation was performed. Follow the approved profile's device instructions.")
            self.status.setText("Media files verified. Original files and library unchanged.")
        self._job=None;job.deleteLater();self._state()

    def closeEvent(self,event):
        if self._job:self._stop();event.ignore();return
        super().closeEvent(event)
