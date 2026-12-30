"""Activate the database-backed Master Library inside the existing main window.

Only updates the old placeholder view.py. Requires its exact known 0.1.0 source
structure and creates a temporary backup first. The main app, DB, adapter,
existing grid and unrelated tools are not modified.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile
from datetime import datetime

root = Path(__file__).resolve().parents[1]
target = root / "src/game_archive_manager/library/view.py"
original = target.read_text(encoding="utf-8")

if "ConnectedLibraryPanel" in original:
    raise SystemExit("Connected Library integration is already present; no changes made.")

anchors = [
    'class LibraryView(QFrame):',
    'self.setObjectName("libraryView")',
    'No games imported yet.',
    'The library database and spreadsheet import ',
    'layout.addWidget(description)',
]
if not all(text in original for text in anchors):
    raise SystemExit("Unexpected library/view.py layout; refusing to replace the existing file.")

replacement = '''"""Master Library frame: stable main-window integration point.

The grid and database adapter remain independent modules. The original
LibraryView public class is retained so existing application imports/tests work.
"""

from PySide6.QtWidgets import QFrame, QVBoxLayout

from .connected_view import ConnectedLibraryPanel


class LibraryView(QFrame):
    """Main application's host for the database-connected Master Library."""

    def __init__(self):
        super().__init__()
        self.setObjectName("libraryView")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.connected_panel = ConnectedLibraryPanel(self)
        layout.addWidget(self.connected_panel, 1)
'''

backup_dir = Path(tempfile.gettempdir()) / "GameArchiveManager" / "integration_backups"
backup_dir.mkdir(parents=True, exist_ok=True)
stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
backup = backup_dir / f"library_view_before_integration_{stamp}.py"
shutil.copy2(target, backup)
temporary = target.with_suffix(".py.integration.tmp")
try:
    temporary.write_text(replacement, encoding="utf-8", newline="\n")
    os.replace(temporary, target)
except Exception:
    temporary.unlink(missing_ok=True)
    raise
print("Database-connected LibraryView activated.")
print(f"Previous placeholder copied to: {backup}")
