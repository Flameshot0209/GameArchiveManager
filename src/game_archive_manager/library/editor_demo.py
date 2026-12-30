"""Launch an explicitly disposable development editor using real library schemas."""
from __future__ import annotations

from contextlib import closing
import csv
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory

from PySide6.QtWidgets import QApplication

from .database import LibraryDatabase
from .digital import DigitalArchive
from .editor_view import TitleEditorPanel
from .package_database import apply_approved_packages, prepare_package_draft
from .package_intelligence import HEADINGS
from .physical import PhysicalCollection


def _demo_database(path: Path):
    """Create fresh synthetic data; refuse to initialize over an existing file.

    Public services own every schema definition. Fixed IDs are fixture data only;
    they keep the historical sandbox tests and examples easy to compare.
    """
    path = Path(path)
    if path.exists():
        raise FileExistsError('Demo requires a new disposable database path')
    LibraryDatabase(path).initialize()
    PhysicalCollection(path).initialize()
    digital = DigitalArchive(path)
    digital.initialize()
    with closing(sqlite3.connect(path)) as db:
        db.execute('PRAGMA foreign_keys=ON')
        with db:
            db.executemany('INSERT INTO games(id,title) VALUES (?,?)', (
                ('demo_sonic', 'Sonic Colors'),
                ('demo_zelda', 'The Legend of Zelda'),
                ('demo_persona', 'Persona 5 Royal'),
            ))
            db.executemany('''INSERT INTO game_versions
                (id,game_id,platform,edition,is_preferred) VALUES (?,?,?,?,?)''', (
                ('sonic_ds', 'demo_sonic', 'DS', '', 1),
                ('sonic_wii', 'demo_sonic', 'Wii', '', 0),
                ('zelda_gba', 'demo_zelda', 'GBA', '', 1),
                ('zelda_ds', 'demo_zelda', 'DS', '', 0),
                ('p5r_ps4', 'demo_persona', 'PS4', '', 1),
            ))
    digital.mark_imported_verified('sonic_ds')
    PhysicalCollection(path).set_copies('zelda_gba', 'Sample Owner', 1)
    # Generated source, never an original spreadsheet or game archive. The
    # package service validates its source and creates the real extension schema.
    with TemporaryDirectory(prefix='gam_demo_package_', dir=path.parent) as folder:
        source = Path(folder) / 'synthetic_collection.csv'
        with source.open('w', encoding='utf-8', newline='') as stream:
            writer = csv.writer(stream)
            writer.writerow(HEADINGS)
            writer.writerow(('Example Compilation', 'DS', '',
                             'Sonic Colors | The Legend of Zelda', '2', 'Yes', 'No'))
        apply_approved_packages(prepare_package_draft(source), path,
                                Path(folder) / 'backups', confirmed=True,
                                development_mode=True)


def main():
    with TemporaryDirectory(prefix='GameArchiveManager_TitleEditor_Demo_') as directory:
        base = Path(directory)
        path = base / 'sample_library.sqlite3'
        _demo_database(path)
        app = QApplication.instance() or QApplication(sys.argv)
        panel = TitleEditorPanel(path, base / 'backups', development_mode=True)
        panel.show()
        return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
