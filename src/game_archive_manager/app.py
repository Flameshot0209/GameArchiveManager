"""Game Archive Manager desktop application."""

import sys

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QApplication,
    QLabel,
    QMainWindow,
    QMessageBox,
    QVBoxLayout,
    QWidget,
)

from . import __version__
from .library.view import LibraryView
from .startup import StartupController, application_icon, configure_windows_identity


class MainWindow(QMainWindow):
    """Main application window."""

    def __init__(self, *, generated_acquisition_mode=False, generated_runtime_run=None,
                 generated_library_runtime_run=None, generated_library_resource_gate=None,
                 generated_acquisition_resource_gate=None, generated_library_legacy_review=False,
                 application_acquisition_session=None):
        if type(generated_acquisition_mode) is not bool:
            raise ValueError("Explicit boolean generated acquisition mode required.")
        if generated_runtime_run is not None and generated_acquisition_mode is not True:
            raise ValueError("Explicit generated acquisition mode required for a selected runtime.")
        if generated_library_runtime_run is not None and generated_acquisition_mode:
            raise ValueError("Select exactly one generated workspace.")
        if generated_acquisition_resource_gate is not None and generated_runtime_run is None:
            raise ValueError("A workload gate requires its exact generated acquisition runtime.")
        if generated_library_resource_gate is not None and generated_library_runtime_run is None:
            raise ValueError("A workload gate requires its exact generated library runtime.")
        if application_acquisition_session is not None and (generated_acquisition_mode
                or generated_library_runtime_run is not None):
            raise ValueError("Select one application workspace.")
        super().__init__()
        self.application_acquisition_session = application_acquisition_session
        self.portable_creation_request = None
        self.library_sync_request = None
        self._shutdown_pending = False
        self._shutdown_prompt = False
        self._shutdown_timer = QTimer(self)
        self._shutdown_timer.setSingleShot(True)
        self._shutdown_timer.timeout.connect(self.close)
        self.application_library_view = None
        self.acquisition_workspace = None
        self.generated_library_placement = None
        self.generated_library_view = None

        self.setWindowTitle("Game Archive Manager")
        self.setWindowIcon(application_icon())
        self.resize(1050, 700)

        central = QWidget()
        central.setObjectName("mainContent")

        layout = QVBoxLayout(central)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        heading = QLabel("Game Archive Manager")
        heading.setObjectName("mainHeading")

        # The native title bar already supplies the application name.
        heading.hide()
        if generated_acquisition_mode:
            # An explicit isolated launch, not a production-library setting.
            # Do not construct LibraryView or read its default database path.
            from .library.generated_acquisition_workspace import GeneratedAcquisitionWorkspace
            self.acquisition_workspace = GeneratedAcquisitionWorkspace(development_mode=True, **(
                {} if generated_runtime_run is None else {"runtime_run": generated_runtime_run,
                    "resource_gate": generated_acquisition_resource_gate}))
            layout.addWidget(self.acquisition_workspace, 1)
            self.setWindowTitle("Game Archive Manager — Generated Acquisition Workspace")
            self.resize(1370, 790)
        elif generated_library_runtime_run is not None:
            from .library.generated_library_placement import GeneratedLibraryPlacement
            self.generated_library_placement = GeneratedLibraryPlacement(generated_library_runtime_run,
                development_mode=True, confirmed=True, resource_gate=generated_library_resource_gate)
            self.generated_library_view = LibraryView(generated_placement=self.generated_library_placement,
                legacy_review=generated_library_legacy_review)
            layout.addWidget(self.generated_library_view, 1)
            self.setWindowTitle("Game Archive Manager — Generated Library Placement")
            self.resize(1370, 790)
        elif application_acquisition_session is not None:
            self.application_library_view = LibraryView(application_session=application_acquisition_session)
            layout.addWidget(self.application_library_view, 1)
        else:
            layout.addWidget(LibraryView(), 1)

        self.setCentralWidget(central)
        self.setMinimumSize(360, 240)

        self.statusBar().showMessage(
            "Generated acquisition only — no production library or production worker dispatch"
            if generated_acquisition_mode else
            "Generated library placement only — no production database or installation"
            if self.generated_library_placement is not None else
            f"Development build v{__version__} - Master Library foundation"
        )

        self.setStyleSheet("""
            QMainWindow,
    QMessageBox, QWidget#mainContent {
                background-color: #191e25;
            }

            QLabel#mainHeading {
                color: #f0f3f7;
                font-family: "Segoe UI";
                font-size: 23pt;
                font-weight: bold;
            }

            QStatusBar {
                background-color: #252b34;
                color: #dce2e9;
            }
        """)

        if self.application_acquisition_session is not None:
            from .library.application_theme import apply_application_theme
            apply_application_theme(self)

    def _wait_to_close(self, event, message):
        self.statusBar().showMessage(message)
        self._shutdown_pending = True
        self.centralWidget().setEnabled(False)
        event.ignore()
        self._shutdown_timer.start(150)

    def closeEvent(self, event):
        if self.application_acquisition_session is not None:
            session = self.application_acquisition_session
            panel = self.application_library_view.connected_panel
            if self._shutdown_prompt:
                event.ignore()
                return
            if not self._shutdown_pending:
                artwork = session.artwork_pipeline.active_handler()
                acquisition = session.pipeline.active_handler()
                reviews = any(getattr(getattr(panel, name, None), "_job", None) is not None
                              for name in ("retained_cleanup_panel", "media_setup_panel",
                                           "conversion_panel", "legacy_cleanup_panel",
                                           "archive_migration_panel", "existing_archive_panel",
                                           "tool_discovery_panel"))
                if artwork or acquisition or reviews:
                    self._shutdown_prompt = True
                    try:
                        answer = QMessageBox.question(
                            self, "Finish work and close GAM?",
                            "GAM is currently working. Finish the current artwork or acquisition attempt, "
                            "safely stop ongoing operations and close automatically? "
                            "Pending artwork will resume next time GAM opens.",
                            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                            QMessageBox.StandardButton.Cancel)
                    finally:
                        self._shutdown_prompt = False
                    if answer != QMessageBox.StandardButton.Yes:
                        # Cancel a deferred cross-edition operation as well; it
                        # must not unexpectedly execute on a later ordinary exit.
                        if self.portable_creation_request is not None and panel.portable_creation_panel is not None:
                            panel.portable_creation_panel._cancel()
                        if self.library_sync_request is not None and panel.library_sync_panel is not None:
                            panel.library_sync_panel._cancel()
                        event.ignore()
                        return
                self._shutdown_pending = True
                panel._application_timer.stop()
                session.shutdown_requested = True
                session.artwork_pipeline.request_stop()
                session.pipeline.request_stop()
            if session.artwork_pipeline.active_handler() or session.pipeline.active_handler():
                self._wait_to_close(event, "Finishing current work; GAM will close automatically.")
                return
            if not panel._close_retained_cleanup() or not panel._close_media_setup() or not panel._close_conversion() or not panel._close_legacy_cleanup() or not panel._close_archive_migration() or not panel._close_existing_archive() or not panel._close_tool_discovery():
                self._wait_to_close(event, "Stopping discovery or verification; GAM will close automatically.")
                return
            self._shutdown_timer.stop()
            panel._application_timer.stop()
            panel._close_artwork_review()
            panel._close_sandbox()
            panel._close_scoped_import_review()
            panel._close_preservation_details()
            panel._close_title_review()
            panel._close_packages()
            session.close()
            self.application_acquisition_session = None
        if self.acquisition_workspace is not None and not self.acquisition_workspace.shutdown():
            self.statusBar().showMessage("Close generated reviews and cancel or finish active transfers before exiting.")
            event.ignore()
            return
        if self.generated_library_view is not None:
            panel = self.generated_library_view.connected_panel
            panel._close_artwork_review()
            panel._close_sandbox()
            panel._close_scoped_import_review()
            panel._close_preservation_details()
            panel._close_title_review()
            panel._close_packages()
        super().closeEvent(event)


def main():
    configure_windows_identity()
    app = QApplication(sys.argv)
    app.setApplicationName("Game Archive Manager")
    app.setApplicationVersion(__version__)
    app.setWindowIcon(application_icon())
    controller = StartupController(app, MainWindow)

    def startup_failed(error):
        print(f"Game Archive Manager startup failed: {error}", file=sys.stderr)
        app.exit(1)

    controller.failed.connect(startup_failed)
    controller.start()
    return app.exec()