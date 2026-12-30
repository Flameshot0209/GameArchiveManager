"""Isolated import workflow demonstration. Writes ONLY to a temporary library.

Run: python -m game_archive_manager.library.import_workflow_demo
Closing this demo removes its temporary library and backup directory.
"""
from __future__ import annotations

import csv
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from PySide6.QtWidgets import QApplication, QMainWindow

from .database import LibraryDatabase
from .digital import DigitalArchive
from .physical import PhysicalCollection
from .import_workflow_view import ExecutableImportReviewPanel


def prepare_demo_environment(root: Path):
    library = root / "temporary_demo_library.sqlite3"
    LibraryDatabase(library).initialize()
    DigitalArchive(library).initialize()
    PhysicalCollection(library).initialize()
    existing = LibraryDatabase(library)
    existing.create_game("Example Adventure", "PS2")
    source = root / "example_game_checklist.csv"
    with source.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(("Game Title", "Preferred Platform", "Downloaded / Archived"))
        writer.writerows((
            ("Example Adventure", "PS2", "Yes"),
            ("Example Adventure", "GameCube", "No"),
            ("Example Puzzle", "DS", "No"),
            ("Example Collection (3 games); Other Game", "PS3", "No"),
        ))
    return library, source


def main():
    with TemporaryDirectory(prefix="GameArchiveManager_Import_Demo_") as folder:
        root = Path(folder)
        library, csv_source = prepare_demo_environment(root)
        app = QApplication(sys.argv)
        window = QMainWindow()
        window.setWindowTitle("Game Archive Manager — Safe Import Sandbox (Temporary Database)")
        window.resize(1240, 860)
        panel = ExecutableImportReviewPanel(library, root / "backups")
        panel.load_file(csv_source)
        window.setCentralWidget(panel)
        window.statusBar().showMessage(
            "TEMPORARY SANDBOX: imports affect only this demo database; real library is untouched"
        )
        window.show()
        return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
