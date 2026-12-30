"""Local setup for already-authorized acquisition sources and destination."""
from pathlib import Path
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QFileDialog, QCheckBox, QMessageBox,
)
from .application_profiles import (
    profile_document, configured_destination, default_artwork_settings,
    save_application_profile, _read_json,
)
from .workspace_tabs import compact_button
from .storage_location import describe_location


class ApplicationProfileDialog(QDialog):
    def __init__(self, session, parent=None):
        super().__init__(parent)
        if session.pipeline.worker_state() != "stopped":
            raise ValueError("Stop active work before changing acquisition settings")
        self.session = session
        self.layout_state = session.layout
        self.data, self.expected = profile_document(self.layout_state)
        if self.data is None:
            self.data = dict(format=1, destination=None, release_rules=[], releases=[],
                             artwork=default_artwork_settings(),
                             limits=dict(download_bytes=64*1024**3, extracted_bytes=128*1024**3))
            self.data["artwork"]["enabled"] = []
        if type(self.data) is not dict or "release_rules" not in self.data or "releases" not in self.data:
            raise ValueError("Existing profile is not a supported configuration")
        self.setWindowTitle("Acquisition Settings")
        self.resize(630, 260)
        layout = QVBoxLayout(self)
        self.destination = QLabel()
        self.destination.setWordWrap(True)
        choose = compact_button(QPushButton("Choose Extraction Folder..."))
        choose.clicked.connect(self._choose_destination)
        row = QHBoxLayout()
        row.addWidget(choose)
        row.addWidget(self.destination, 1)
        layout.addLayout(row)
        self.staging = QLabel()
        self.staging.setWordWrap(True)
        choose_staging = compact_button(QPushButton("Choose Download Folder..."))
        choose_staging.clicked.connect(self._choose_staging)
        reset_staging = compact_button(QPushButton("Use App Default"))
        reset_staging.clicked.connect(self._reset_staging)
        row = QHBoxLayout()
        row.addWidget(choose_staging)
        row.addWidget(reset_staging)
        row.addWidget(self.staging, 1)
        layout.addLayout(row)
        self.original_staging = self.data.get("staging")
        self.catalog = QLabel()
        self.catalog.setWordWrap(True)
        load = compact_button(QPushButton("Choose Authorized Catalog..."))
        load.clicked.connect(self._load_catalog)
        row = QHBoxLayout()
        row.addWidget(load)
        row.addWidget(self.catalog, 1)
        layout.addLayout(row)
        self.artwork = QCheckBox("Retrieve front covers from public Libretro and GameTDB sources")
        self.artwork.setChecked(any(name in self.data.get("artwork", {}).get("enabled", [])
                                    for name in ("Libretro", "GameTDB")))
        layout.addWidget(self.artwork)
        notice = QLabel("Only use a catalog whose automated source access and downloads are authorized. "
                        "No account or credential is required. LaunchBox remains off unless a verified "
                        "provider profile explicitly enables it. Changes take effect on next launch.")
        notice.setWordWrap(True)
        layout.addWidget(notice)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self._refresh()

    def _refresh(self):
        value = self.data.get("destination")
        self.destination.setText(describe_location(value, "No extraction folder selected"))
        stage = self.data.get("staging")
        self.staging.setText(describe_location(stage, "Application-owned staging"))
        self.catalog.setText(f"{len(self.data['releases'])} permitted release entries")

    def _choose_destination(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose Extraction Folder", str(self.layout_state.root.parent))
        if folder:
            try:
                self.data["destination"] = configured_destination(self.layout_state, folder)
                self._refresh()
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, "Folder refused", str(exc))

    def _choose_staging(self):
        folder = QFileDialog.getExistingDirectory(self, "Choose Download Folder", str(self.layout_state.root.parent))
        if folder:
            try:
                self.data["staging"] = configured_destination(self.layout_state, folder)
                self._refresh()
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, "Folder refused", str(exc))

    def _reset_staging(self):
        self.data.pop("staging", None)
        self._refresh()

    def _load_catalog(self):
        path, _ = QFileDialog.getOpenFileName(self, "Choose Authorized Release Catalog", "", "JSON (*.json)")
        if not path:
            return
        try:
            data = _read_json(Path(path), 8 * 1024 * 1024)
            if (type(data) is not dict or not isinstance(data.get("releases"), list)
                    or not isinstance(data.get("release_rules"), list)):
                raise ValueError("Catalog requires release_rules and releases arrays")
            self.data["releases"] = data["releases"]
            self.data["release_rules"] = data["release_rules"]
            if "limits" in data:
                self.data["limits"] = data["limits"]
            self._refresh()
        except (OSError, ValueError, TypeError) as exc:
            QMessageBox.warning(self, "Catalog refused", str(exc))

    def _save(self):
        if self.session.pipeline.worker_state() != "stopped":
            QMessageBox.warning(self, "Active work", "Stop active work before saving these settings.")
            return
        if self.data.get("staging") != self.original_staging and any(
                job.state != "complete" for job in self.session.pipeline.jobs()):
            QMessageBox.warning(self, "Unfinished acquisition",
                                "Complete existing acquisition jobs before changing the download folder.")
            return
        if self.artwork.isChecked():
            previous = self.data.get("artwork", {})
            defaults = default_artwork_settings()
            if previous.get("launchbox_access_verified") is True and "LaunchBox" in previous.get("enabled", []):
                defaults["enabled"].append("LaunchBox")
                defaults["launchbox_access_verified"] = True
                defaults["launchbox_index"] = previous.get("launchbox_index")
                defaults["rules"].extend(rule for rule in previous.get("rules", [])
                                         if rule.get("host") == "images.launchbox-app.com")
            self.data["artwork"] = defaults
        else:
            self.data["artwork"] = dict(enabled=[], rules=[], gametdb_index=None,
                                        launchbox_index=None, launchbox_access_verified=False)
        try:
            save_application_profile(self.layout_state, self.data, self.expected)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            QMessageBox.warning(self, "Settings not saved", str(exc))
            return
        self.session.profile_restart_required = True
        self.session.artwork_pipeline.request_stop()
        self.accept()
