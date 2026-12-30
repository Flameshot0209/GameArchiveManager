"""Narrow, guarded UI-only patch for the existing game import review window.

Run from project root after extracting this package:
    python tools/activate_resizable_import_review.py

Only the two previously committed review widget sources may be changed.
The integration under development (connected_view.py, main_import_dialog.py)
is not modified. Original files are backed up outside the Git working tree.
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
LIBRARY = ROOT / "src" / "game_archive_manager" / "library"
FILES = {
    "import_review_view.py": "372747aa8f80aeb94bab0b8ac2a8502f65eb3b56dc6f27d50eca4a27fcd22c3b",
    "import_workflow_view.py": "dad988f04d51b8d410a4448cca668e2d59a1259501f01721a76a91fafed919db",
}


def replace_exact(content: str, before: str, after: str) -> str:
    if content.count(before) != 1:
        raise ValueError(f"Expected exactly one UI anchor; found {content.count(before)}: {before[:80]!r}")
    return content.replace(before, after, 1)


def patch_review_view(content: str) -> str:
    content = replace_exact(
        content,
        "    QAbstractItemView, QFileDialog, QHBoxLayout, QHeaderView, QInputDialog,\n"
        "    QLabel, QLineEdit, QMessageBox, QPushButton, QTableView, QTextEdit,\n"
        "    QVBoxLayout, QWidget,\n",
        "    QAbstractItemView, QFileDialog, QHBoxLayout, QHeaderView, QInputDialog,\n"
        "    QLabel, QLineEdit, QMessageBox, QPushButton, QSplitter, QTableView, QTextEdit,\n"
        "    QVBoxLayout, QWidget,\n",
    )
    content = replace_exact(
        content,
        "        headers = self.table.horizontalHeader()\n"
        "        headers.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)\n"
        "        for column in (0, 2, 3, 4, 5):\n"
        "            headers.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)\n"
        "        root.addWidget(self.table, 1)\n\n"
        "        self.details = QTextEdit()\n"
        "        self.details.setObjectName(\"reviewDetails\")\n"
        "        self.details.setReadOnly(True)\n"
        "        self.details.setFixedHeight(95)\n"
        "        self.details.setPlainText(\"Select a proposed game to see its source details and any import warnings.\")\n"
        "        root.addWidget(self.details)\n",
        "        headers = self.table.horizontalHeader()\n"
        "        # Resizable by the user, not forced back to content widths after every change.\n"
        "        headers.setStretchLastSection(False)\n"
        "        headers.setMinimumSectionSize(56)\n"
        "        headers.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)\n"
        "        for column, width in enumerate((92, 360, 118, 126, 154, 176)):\n"
        "            self.table.setColumnWidth(column, width)\n\n"
        "        self.details = QTextEdit()\n"
        "        self.details.setObjectName(\"reviewDetails\")\n"
        "        self.details.setReadOnly(True)\n"
        "        self.details.setMinimumHeight(48)\n"
        "        self.details.setPlainText(\"Select a proposed game to see its source details and any import warnings.\")\n\n"
        "        # Drag the horizontal splitter to give the game table or details more room.\n"
        "        # Both panes participate in resizing; nothing is locked at three rows.\n"
        "        self.review_splitter = QSplitter(Qt.Orientation.Vertical, self)\n"
        "        self.review_splitter.setObjectName(\"importReviewSplitter\")\n"
        "        self.review_splitter.setChildrenCollapsible(False)\n"
        "        self.review_splitter.setHandleWidth(8)\n"
        "        self.review_splitter.addWidget(self.table)\n"
        "        self.review_splitter.addWidget(self.details)\n"
        "        self.review_splitter.setStretchFactor(0, 7)\n"
        "        self.review_splitter.setStretchFactor(1, 1)\n"
        "        self.review_splitter.setSizes([650, 90])\n"
        "        root.addWidget(self.review_splitter, 1)\n",
    )
    content = replace_exact(
        content,
        "            QHeaderView::section { background: #2a405d; color: #f0f5ff;\n"
        "                                   border: none; border-right: 1px solid #3d5879;\n"
        "                                   font-weight: 600; padding: 8px; }\n",
        "            QHeaderView::section { background: #2a405d; color: #f0f5ff;\n"
        "                                   border: none; border-right: 1px solid #3d5879;\n"
        "                                   font-weight: 600; padding: 8px; }\n"
        "            QSplitter::handle:vertical { background: #3e5b7d; border-radius: 3px; }\n"
        "            QSplitter::handle:vertical:hover { background: #74a0ce; }\n",
    )
    return content


def patch_workflow_view(content: str) -> str:
    content = replace_exact(
        content,
        "        self.layout().insertWidget(self.layout().count() - 1, matching)\n\n"
        "        execute_bar = QHBoxLayout()\n",
        "        # The matching options are important for duplicates, but should not\n"
        "        # permanently crowd a 1,000-row review table.\n"
        "        self.match_controls = matching\n"
        "        self.match_toggle = QPushButton(\"Show existing-game matching options ▸\", self)\n"
        "        self.match_toggle.setObjectName(\"toggleImportMatching\")\n"
        "        self.match_toggle.setCheckable(True)\n"
        "        self.match_toggle.setToolTip(\"Expand to attach or match an existing game or console version.\")\n"
        "        self.match_controls.setHidden(True)\n"
        "        self.layout().insertWidget(self.layout().count() - 1, self.match_toggle)\n"
        "        self.layout().insertWidget(self.layout().count() - 1, matching)\n"
        "        self.match_toggle.toggled.connect(self._toggle_matching_controls)\n\n"
        "        execute_bar = QHBoxLayout()\n",
    )
    content = replace_exact(
        content,
        "    def load_file(self, path, *, platform_fallback=None):\n",
        "    def _toggle_matching_controls(self, expanded: bool) -> None:\n"
        "        self.match_controls.setHidden(not expanded)\n"
        "        self.match_toggle.setText(\n"
        "            \"Hide existing-game matching options ▾\" if expanded\n"
        "            else \"Show existing-game matching options ▸\"\n"
        "        )\n\n"
        "    def load_file(self, path, *, platform_fallback=None):\n",
    )
    return content


def make_updates() -> dict[Path, bytes]:
    changed: dict[Path, bytes] = {}
    for filename, digest in FILES.items():
        path = LIBRARY / filename
        if not path.is_file():
            raise FileNotFoundError(path)
        raw = path.read_bytes()
        normalized = raw.decode("utf-8").replace("\r\n", "\n")
        actual = sha256(normalized.encode("utf-8")).hexdigest()
        if actual != digest:
            raise RuntimeError(f"Unexpected edits in {filename}; refusing to patch (expected {digest}, saw {actual}).")
        updated = patch_review_view(normalized) if filename == "import_review_view.py" else patch_workflow_view(normalized)
        compile(updated, str(path), "exec")
        changed[path] = updated.encode("utf-8")
    return changed


def main() -> None:
    modified = subprocess.run(
        ["git", "diff", "--quiet", "HEAD", "--", *[str((LIBRARY / k).relative_to(ROOT)) for k in FILES]],
        cwd=ROOT, check=False,
    )
    if modified.returncode != 0:
        raise SystemExit("A target review module has uncommitted changes. No files were modified.")

    updates = make_updates()  # Validate BOTH changes before applying either one.
    backups = Path(tempfile.gettempdir()) / "GameArchiveManager" / "review_layout_backups"
    backups.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    for source in updates:
        shutil.copy2(source, backups / f"{source.stem}_{stamp}.py")
    for source, updated in updates.items():
        temporary = source.with_suffix(".py.resizable.tmp")
        try:
            temporary.write_bytes(updated)
            os.replace(temporary, source)
        finally:
            temporary.unlink(missing_ok=True)
    print("Import review layout updated: resizable table/details and collapsible matching tools.")
    print("Source backups:", backups)
    print("No SQLite databases, spreadsheets, or game archives were changed.")


if __name__ == "__main__":
    main()
