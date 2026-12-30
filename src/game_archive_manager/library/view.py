"""Master Library frame: stable main-window integration point.

The grid and database adapter remain independent modules. The original
LibraryView public class is retained so existing application imports/tests work.
"""

from PySide6.QtWidgets import QFrame, QVBoxLayout

from .connected_view import ConnectedLibraryPanel


class LibraryView(QFrame):
    """Main application's host for the database-connected Master Library."""

    def __init__(self, *, generated_placement=None, legacy_review=False, application_session=None):
        super().__init__()
        self.setObjectName("libraryView")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.connected_panel = ConnectedLibraryPanel(self, compact_workspace=not legacy_review,
            application_session=application_session,
            live_workspace=generated_placement is not None and not legacy_review, **(
            {} if generated_placement is None else {"generated_placement": generated_placement}))
        layout.addWidget(self.connected_panel, 1)
