"""Standalone, isolated Master Library preview using demonstration records only.

Launch: python -m game_archive_manager.library.grid_preview
No database, archives, or user spreadsheets are read or written.
"""

from __future__ import annotations

import sys

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPixmap
from PySide6.QtWidgets import QApplication, QMainWindow

from .grid_view import MasterLibraryGrid


DEMO_GAMES = [
    {
        "id": "demo-01", "title": "Example Adventure", "preferred_platform": "PS2",
        "versions": [
            {"id": "demo-v1", "platform": "PS2", "is_preferred": True,
             "verified": True, "origin": "import", "physical_copies": 2},
            {"id": "demo-v2", "platform": "GameCube", "is_preferred": False,
             "verified": False, "physical_copies": 1},
        ],
    },
    {
        "id": "demo-02", "title": "Example Racing", "preferred_platform": "PSP",
        "versions": [
            {"id": "demo-v3", "platform": "PSP", "is_preferred": True,
             "verified": True, "origin": "application", "physical_copies": 0},
        ],
    },
    {
        "id": "demo-03", "title": "Example Puzzle", "preferred_platform": "DS",
        "versions": [
            {"id": "demo-v4", "platform": "DS", "is_preferred": True,
             "verified": False, "physical_copies": 1},
        ],
    },
]


def demo_front_covers():
    """Clearly labeled synthetic artwork; never request or load real covers."""
    covers = {}
    for vid, label, color in (
        ("demo-v1", "PS2", "#274A79"),
        ("demo-v2", "GameCube", "#59417B"),
        ("demo-v3", "PSP", "#236C67"),
    ):
        image = QPixmap(180, 270)
        image.fill(QColor(color))
        painter = QPainter(image)
        painter.setPen(QColor("#F0F5FA"))
        painter.setFont(QFont("Segoe UI", 18, QFont.Weight.Bold))
        painter.drawText(image.rect(), Qt.AlignmentFlag.AlignCenter, label + "\nDEMO")
        painter.end()
        covers[vid] = image
    return covers


def main():
    app = QApplication(sys.argv)
    window = QMainWindow()
    window.setWindowTitle("Game Archive Manager — Master Library Preview (Demo Only)")
    window.resize(1100, 670)
    view = MasterLibraryGrid()
    view.set_library(DEMO_GAMES, front_covers=demo_front_covers())
    view.cover_toggle.setChecked(True)
    window.setCentralWidget(view)
    window.statusBar().showMessage("DEMO DATA ONLY — no databases, spreadsheets or game files modified")
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
