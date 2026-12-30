"""Separate confirmation, never part of the normal copy-and-register button."""
import json
from PySide6.QtWidgets import (QWidget,QVBoxLayout,QHBoxLayout,QLabel,QPushButton,QLineEdit,
    QComboBox,QPlainTextEdit,QMessageBox)
from .archive_migration_panel import _Job
from .migrated_source_cleanup import receipts,review,cleanup


class MigratedSourceCleanupPanel(QWidget):
    def __init__(self,session,parent=None):
        super().__init__(parent)
        self.setWindowTitle("Review Retained Originals")
        self.session=session;self._job=None;self._plan=None
        outer=QVBoxLayout(self)
        notice=QLabel("Optional permanent removal only after a verified migration. GAM rechecks the registered replacement and every original. Unrecognized files and directories are never removed.")
        notice.setWordWrap(True);outer.addWidget(notice)
        row=QHBoxLayout();outer.addLayout(row)
        self.search=QLineEdit();self.search.setPlaceholderText("Filter migrated source path")
        self.items=QComboBox();self.items.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.items.setMinimumContentsLength(12)
        self.refresh=QPushButton("Refresh")
        row.addWidget(self.search,1);row.addWidget(self.items,2);row.addWidget(self.refresh)
        self.details=QPlainTextEdit();self.details.setReadOnly(True);outer.addWidget(self.details,1)
        row=QHBoxLayout();outer.addLayout(row)
        self.review_button=QPushButton("Review Originals")
        self.remove_button=QPushButton("Remove Reviewed Originals")
        self.stop_button=QPushButton("Stop")
        for w in (self.review_button,self.remove_button,self.stop_button):row.addWidget(w)
        row.addStretch()
        self.status=QLabel();self.status.setWordWrap(True);outer.addWidget(self.status)
        self.refresh.clicked.connect(self._populate);self.search.textChanged.connect(self._populate)
        self.items.currentIndexChanged.connect(self._invalidate)
        self.review_button.clicked.connect(self._review);self.remove_button.clicked.connect(self._remove);self.stop_button.clicked.connect(self._stop)
        self._populate()

    def _state(self):
        idle=self._job is None
        for w in (self.search,self.items,self.refresh):w.setEnabled(idle)
        self.review_button.setEnabled(idle and self.items.currentIndex()>=0)
        self.remove_button.setEnabled(idle and self._plan is not None and bool(self._plan.present))
        self.stop_button.setEnabled(not idle)

    def _invalidate(self,*_):
        self._plan=None;self._state()

    def _populate(self,*_):
        old=self.items.currentData();self.items.clear()
        query=self.search.text().casefold().strip()
        try:
            for receipt_id,source,target,count in receipts(self.session):
                if query in source.casefold() or query in target.casefold():
                    self.items.addItem(f"{source} ({count} retained records)",receipt_id)
            index=self.items.findData(old)
            if index>=0:self.items.setCurrentIndex(index)
            if self.items.currentIndex()<0:
                self.details.setPlainText("No matching retained-source receipt. Earlier migrations without exact cleanup receipts are deliberately excluded.")
        except Exception as exc:self.status.setText(str(exc))
        self._invalidate()

    def _launch(self,mode,operation):
        self._mode=mode;self._job=_Job(operation,self)
        self._job.progress.connect(self.status.setText)
        self._job.finished.connect(self._finished);self._state();self._job.start()

    def _review(self):
        if not self.review_button.isEnabled():return
        self._plan=None;rid=self.items.currentData()
        self._launch("review",lambda cancel,progress:review(self.session,rid,cancelled=cancel,progress=progress))

    def _remove(self):
        plan=self._plan
        if plan is None or not plan.present or self._job:return
        if QMessageBox.warning(self,"Permanently remove originals?",
            f"Permanently delete {len(plan.present)} exact source files shown in this review? The registered replacement will be reverified and held open. This cannot be undone. Do not proceed if you want a second backup.",
            QMessageBox.StandardButton.Yes|QMessageBox.StandardButton.No,QMessageBox.StandardButton.No)!=QMessageBox.StandardButton.Yes:return
        self._plan=None
        self._launch("remove",lambda cancel,progress:cleanup(self.session,plan,confirmed=True,cancelled=cancel,progress=progress))

    def _stop(self):
        if self._job:self._job.cancelled.set();self.status.setText("Stopping safely; completed removals are recorded.")

    def _finished(self):
        job=self._job
        if job.error:self.status.setText(job.error+" ? review again before retrying.")
        elif self._mode=="review":
            plan=job.result;self._plan=plan;raw=json.loads(plan.data_json)
            lines=["Registered replacement: "+raw["target_root"],"Retained source: "+raw["source_root"],"",
                "Only the following exact files are eligible for permanent removal:"]
            for i in plan.present:
                pair=raw["pairs"][i]
                lines.append(pair["source"]["observed_path"]+"\n  SHA-256: "+pair["sha256"])
            for i in plan.absent:lines.append("Already absent (not removed by GAM): "+raw["pairs"][i]["source"]["observed_path"])
            self.details.setPlainText("\n".join(lines))
            self.status.setText(f"{len(plan.present)} verified originals; {len(plan.absent)} absent. Separate approval required.")
        else:
            deleted,absent=job.result
            self.details.setPlainText("Removed exact originals:\n"+"\n".join(deleted)+
                "\nAlready absent (not removed by GAM):\n"+"\n".join(absent))
            self.status.setText(f"Removed {len(deleted)} exact originals. Registered replacement unchanged.")
        self._job=None;job.deleteLater()
        if self._mode=="remove":
            result_text=self.details.toPlainText()
            self._populate()
            self.details.setPlainText(result_text)
        self._state()

    def closeEvent(self,event):
        if self._job:self._stop();event.ignore();return
        super().closeEvent(event)
