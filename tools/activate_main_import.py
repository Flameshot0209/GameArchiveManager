"""Activate the development-only spreadsheet import button in ConnectedLibraryPanel.

Deliberate one-file integration. Refuses unexpected/dirty source; snapshots the
previous tracked module outside the project before replacing it atomically.
No SQLite database, spreadsheet, master list, archive, or other module is touched.

Run from the project: python tools/activate_main_import.py
"""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
TARGET = ROOT / "src/game_archive_manager/library/connected_view.py"
EXPECTED_SHA256 = "8d4169f0b156fe525cccf1159f166ae6a1673b2405716de24a417c8907b47197"


def apply_once(content: str) -> str:
    """Transform only the previous known source; fail on any unexpected edits."""
    signature = sha256(content.replace("\r\n", "\n").encode("utf-8")).hexdigest()
    if signature != EXPECTED_SHA256:
        raise RuntimeError(
            "Unexpected connected_view.py contents. Refusing automatic integration; "
            "no files changed. Check the original milestone before proceeding."
        )
    operations = [
        (
            "from .physical import PhysicalCollection\n",
            "from .physical import PhysicalCollection\n"
            "from .main_import_dialog import DevelopmentLibraryImportDialog\n",
        ),
        (
            "        actions.addWidget(self.open_button)\n\n"
            "        self.refresh_button = QPushButton(\"Refresh\")",
            "        actions.addWidget(self.open_button)\n\n"
            "        self.import_button = QPushButton(\"Import Spreadsheet...\")\n"
            "        self.import_button.setObjectName(\"importSpreadsheetIntoDevelopment\")\n"
            "        self.import_button.setToolTip(\n"
            "            \"Import CSV/Excel into the connected development library only. \"\n"
            "            \"Every row and final write must be confirmed.\"\n"
            "        )\n"
            "        self.import_button.setEnabled(False)\n"
            "        actions.addWidget(self.import_button)\n\n"
            "        self.refresh_button = QPushButton(\"Refresh\")",
        ),
        (
            "        self.refresh_button.clicked.connect(self.refresh)\n\n"
            "        self.setStyleSheet",
            "        self.refresh_button.clicked.connect(self.refresh)\n"
            "        self.import_button.clicked.connect(self.open_spreadsheet_import)\n"
            "        self._import_dialog = None\n\n"
            "        self.setStyleSheet",
        ),
        (
            "        self.refresh_button.setEnabled(True)\n"
            "        self.create_button.setEnabled(not self.development_path.exists())",
            "        self.refresh_button.setEnabled(True)\n"
            "        self.import_button.setEnabled(\n"
            "            self._import_dialog is None and\n"
            "            candidate.resolve() == self.development_path.resolve()\n"
            "        )\n"
            "        self.create_button.setEnabled(not self.development_path.exists())",
        ),
        (
            "    def refresh(self) -> bool:\n",
            "    def open_spreadsheet_import(self) -> bool:\n"
            "        \"\"\"Open a review window only for the explicit development database.\"\"\"\n"
            "        if (self.library_path is None or not self.library_path.is_file() or\n"
            "                self.library_path.resolve() != self.development_path.resolve()):\n"
            "            return False\n"
            "        if self._import_dialog is not None:\n"
            "            self._import_dialog.raise_()\n"
            "            self._import_dialog.activateWindow()\n"
            "            return True\n"
            "        self._import_dialog = DevelopmentLibraryImportDialog(\n"
            "            self.development_path, self.development_path.parent / \"import_backups\",\n"
            "            self, on_imported=self._after_import,\n"
            "        )\n"
            "        self._import_dialog.finished.connect(self._finish_import_dialog)\n"
            "        self.open_button.setEnabled(False)\n"
            "        self.create_button.setEnabled(False)\n"
            "        self.import_button.setEnabled(False)\n"
            "        self._import_dialog.show()\n"
            "        return True\n\n"
            "    def _after_import(self):\n"
            "        \"\"\"Refresh the same development library after an approved transaction.\"\"\"\n"
            "        if (self.library_path is not None and\n"
            "                self.library_path.resolve() == self.development_path.resolve()):\n"
            "            self.refresh()\n\n"
            "    def _finish_import_dialog(self, _result):\n"
            "        self._import_dialog = None\n"
            "        self.open_button.setEnabled(True)\n"
            "        self.create_button.setEnabled(not self.development_path.exists())\n"
            "        self.import_button.setEnabled(\n"
            "            self.library_path is not None and self.library_path.is_file() and\n"
            "            self.library_path.resolve() == self.development_path.resolve()\n"
            "        )\n\n"
            "    def refresh(self) -> bool:\n",
        ),
    ]
    updated = content.replace("\r\n", "\n")
    for before, after in operations:
        if updated.count(before) != 1:
            raise RuntimeError("Integration anchor mismatch; refused to change module")
        updated = updated.replace(before, after, 1)
    return updated


def main():
    if not TARGET.is_file():
        raise SystemExit("Expected main Library panel source is missing")
    for required in (
        ROOT / "src/game_archive_manager/library/main_import_dialog.py",
        ROOT / "src/game_archive_manager/library/import_workflow_view.py",
    ):
        if not required.is_file():
            raise SystemExit(f"Required import module is missing: {required}")

    current = TARGET.read_text(encoding="utf-8")
    if "DevelopmentLibraryImportDialog" in current:
        raise SystemExit("Development import integration is already present; no files modified")

    # Do not accidentally overwrite unrelated work on a committed module.
    check = subprocess.run(
        ["git", "diff", "--quiet", "HEAD", "--", "src/game_archive_manager/library/connected_view.py"],
        cwd=ROOT, check=False,
    )
    if check.returncode != 0:
        raise SystemExit("connected_view.py has changes since last commit. Refusing integration")
    updated = apply_once(current)

    destination = Path(tempfile.gettempdir()) / "GameArchiveManager" / "integration_backups"
    destination.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    backup = destination / f"connected_view_before_import_{stamp}.py"
    shutil.copy2(TARGET, backup)
    replacement = TARGET.with_suffix(".py.main_import.tmp")
    try:
        replacement.write_text(updated, encoding="utf-8", newline="\n")
        os.replace(replacement, TARGET)
    finally:
        replacement.unlink(missing_ok=True)
    print("Main Library development-only import button activated.")
    print(f"Original source backup: {backup}")
    print("No database, spreadsheet, or archive was changed.")


if __name__ == "__main__":
    main()
