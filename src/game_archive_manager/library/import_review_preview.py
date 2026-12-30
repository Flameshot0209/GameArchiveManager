"""Standalone, safely simulated import review window.

Launch with: python -m game_archive_manager.library.import_review_preview
All initial sample records live in memory. Choosing a real file is read-only.
"""
from __future__ import annotations

import sys

from PySide6.QtWidgets import QApplication, QMainWindow

from .import_mapping import PreparedImport, PreparedGameRow
from .import_review_view import ImportReviewPanel


def demo_plan() -> PreparedImport:
    """A tiny, in-memory sample with safe, ambiguous and invalid examples."""
    def row(number, title, platform, status, intent, resolution, warnings=()):
        return PreparedGameRow(
            source_row=number, title_or_package=title, platform=platform,
            original_status=status, archival_intent=intent, covered_games="",
            linked_record="", vimms_search="", size_confidence="",
            covered_count="", archive_package="", resolution=resolution,
            candidate_game_ids=(), warnings=warnings, raw_cells=(title, platform, status),
        )
    return PreparedImport(
        source_file="DEMONSTRATION ONLY — no actual spreadsheet",
        source_sha256="0" * 64,
        worksheet="Example Checklist", header_row=1,
        headers=("Game Title", "Preferred Platform", "Downloaded / Archived"),
        column_mapping={"title_or_package": 0, "platform": 1, "status": 2},
        platform_fallback=None,
        rows=(
            row(2, "Example Adventure", "PS2", "Yes", "imported_verified", "proposed_new"),
            row(3, "Example Puzzle", "DS", "No", "pending", "proposed_new"),
            row(4, "Example Collection (3 games)", "PS3", "No", "pending", "requires_review",
                ("Multi-game package: review each logical game before import",)),
            row(5, "Example Racing", "PSP", "???", "review_status", "requires_review",
                ("Unknown or missing archive status: never assume Verified",)),
        ),
        warnings=("DEMO RECORDS ONLY — no source files or databases were opened.",),
    )


def main():
    app = QApplication(sys.argv)
    window = QMainWindow()
    window.setWindowTitle("Game Archive Manager — Spreadsheet Import Review (Preview Only)")
    window.resize(1210, 730)
    panel = ImportReviewPanel()
    panel.set_plan(demo_plan())
    window.setCentralWidget(panel)
    window.statusBar().showMessage("PREVIEW ONLY — no import is performed and no game files are modified")
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
