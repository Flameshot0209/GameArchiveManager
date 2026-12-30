"""Apply presentation-only grid theme hooks to the uncommitted GUI preview.

Only edits grid_view.py after confirming both exact insertion points. Preserves
original text in a timestamped backup under the user's temp directory.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import tempfile
from datetime import datetime


root = Path(__file__).resolve().parents[1]
target = root / "src/game_archive_manager/library/grid_view.py"
original = target.read_text(encoding="utf-8")
if "apply_library_theme(self)" in original or "decorate_library_rows(self.tree)" in original:
    raise SystemExit("Theme is already applied; refusing to apply it twice.")

anchor_1 = "    def set_library(self, games: Sequence[Mapping]):"
anchor_2 = "        self._filter(self.search.text())"
if original.count(anchor_1) != 1 or original.count(anchor_2) != 1:
    raise SystemExit("Unexpected grid_view.py structure. No changes made.")

insertion_1 = (
    "        # Presentation layer only; the tree model remains unchanged.\n"
    "        from .grid_theme import apply_library_theme\n"
    "        apply_library_theme(self)\n\n" + anchor_1
)
insertion_2 = (
    "        from .grid_theme import decorate_library_rows\n"
    "        decorate_library_rows(self.tree)\n" + anchor_2
)
updated = original.replace(anchor_1, insertion_1, 1).replace(anchor_2, insertion_2, 1)
backup_dir = Path(tempfile.gettempdir()) / "GameArchiveManager" / "grid_backups"
backup_dir.mkdir(parents=True, exist_ok=True)
stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
backup_path = backup_dir / f"grid_view_before_theme_{stamp}.py"
shutil.copy2(target, backup_path)

temp_path = target.with_suffix(".py.tmp")
try:
    temp_path.write_text(updated, encoding="utf-8", newline="\n")
    os.replace(temp_path, target)
except Exception:
    temp_path.unlink(missing_ok=True)
    raise
print("Theme hooks added to uncommitted grid_view.py")
print(f"Original copy: {backup_path}")
