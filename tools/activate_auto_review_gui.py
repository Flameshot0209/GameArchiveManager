"""Guarded, single-file integration of Auto Review into the executable import UI.

Refuses changed/unknown source. Saves a timestamped backup to system temp,
then atomically updates only import_workflow_view.py. No database is accessed.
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
TARGET = ROOT / "src/game_archive_manager/library/import_workflow_view.py"
EXPECTED_SHA256 = "a4e11167477893f849e173217bf5c9e5da99de797fe20ae03ba07146ad0cb5f6"


def replace_once(source: str, before: str, after: str) -> str:
    count = source.count(before)
    if count != 1:
        raise ValueError(f"Expected one code anchor; found {count}: {before[:100]!r}")
    return source.replace(before, after, 1)


def patch(source: str) -> str:
    source = replace_once(
        source,
        "        self.execute_button.clicked.connect(self.execute_import)\n"
        "        self._refresh_selection()\n\n"
        "    def _toggle_matching_controls",
        "        self.execute_button.clicked.connect(self.execute_import)\n"
        "        self._refresh_selection()\n"
        "        from .import_auto_review_gui import ImportAutoReviewUI\n"
        "        self.auto_review_ui = ImportAutoReviewUI(self)\n\n"
        "    def _toggle_matching_controls",
    )
    source = replace_once(
        source,
        "        draft = ImportExecutionDraft(plan, database_path=self.database_path,\n"
        "                                     backup_directory=self.backup_directory)\n"
        "        self.draft = None",
        "        draft = ImportExecutionDraft(plan, database_path=self.database_path,\n"
        "                                     backup_directory=self.backup_directory)\n"
        "        if hasattr(self, 'auto_review_ui'):\n"
        "            self.auto_review_ui.reset_for_new_plan()\n"
        "        self.draft = None",
    )
    source = replace_once(
        source,
        "        self._load_targets()\n"
        "        self._refresh_summary()\n"
        "        self._refresh_selection()\n\n"
        "    def _load_targets(self):",
        "        self._load_targets()\n"
        "        self._refresh_summary()\n"
        "        self._refresh_selection()\n"
        "        if hasattr(self, 'auto_review_ui'):\n"
        "            self.auto_review_ui.refresh_actions()\n\n"
        "    def _load_targets(self):",
    )
    source = replace_once(
        source,
        "    def _update_row(self, number):\n"
        "        self.model.announce_changed(number)\n"
        "        self._refresh_selection()\n"
        "        self._refresh_summary()\n",
        "    def _update_row(self, number):\n"
        "        self.model.announce_changed(number)\n"
        "        self._refresh_selection()\n"
        "        self._refresh_summary()\n"
        "        if hasattr(self, 'auto_review_ui'):\n"
        "            self.auto_review_ui.after_decision()\n",
    )
    source = replace_once(
        source,
        "            if decision:\n"
        "                self.details.append(f\"\\nChosen decision: {LABELS.get(decision.action, decision.action)}\")\n",
        "            if decision:\n"
        "                self.details.append(f\"\\nChosen decision: {LABELS.get(decision.action, decision.action)}\")\n"
        "        if hasattr(self, 'auto_review_ui'):\n"
        "            self.auto_review_ui.add_selection_explanation()\n",
    )
    source = replace_once(
        source,
        "        self._finalized = True\n"
        "        self.safety.setText(\"IMPORT COMPLETED",
        "        self._finalized = True\n"
        "        if hasattr(self, 'auto_review_ui'):\n"
        "            self.auto_review_ui.freeze()\n"
        "        self.safety.setText(\"IMPORT COMPLETED",
    )
    compile(source, str(TARGET), "exec")
    return source


def main() -> None:
    relative = TARGET.relative_to(ROOT)
    if subprocess.run(["git", "diff", "--quiet", "HEAD", "--", str(relative)],
                      cwd=ROOT, check=False).returncode != 0:
        raise SystemExit("Import workflow source has uncommitted changes; nothing modified.")
    if not TARGET.is_file():
        raise SystemExit(f"Target source missing: {TARGET}")
    raw = TARGET.read_bytes()
    normalized = raw.decode("utf-8").replace("\r\n", "\n")
    actual = sha256(normalized.encode("utf-8")).hexdigest()
    if actual != EXPECTED_SHA256:
        raise SystemExit("Unexpected import workflow version; nothing modified. "
                         f"Expected {EXPECTED_SHA256}, got {actual}.")
    updated = patch(normalized).encode("utf-8")
    backup_dir = Path(tempfile.gettempdir()) / "GameArchiveManager" / "auto_review_gui_backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / ("import_workflow_view_" + datetime.now().strftime("%Y%m%d_%H%M%S_%f") + ".py")
    shutil.copy2(TARGET, backup)
    tmp = TARGET.with_suffix(".py.auto_review.tmp")
    try:
        tmp.write_bytes(updated)
        os.replace(tmp, TARGET)
    finally:
        tmp.unlink(missing_ok=True)
    print("Auto Review controls integrated into the existing import window.")
    print("Original source backed up to:", backup)
    print("No SQLite databases, existing checklists, or game archives were modified.")


if __name__ == "__main__":
    main()
