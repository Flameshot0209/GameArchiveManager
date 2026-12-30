"""Disposable sandbox for inspecting inferred package relationships.

Run: python -m game_archive_manager.library.package_tree_demo --source "...Master Archive - All Games.csv"
No real library or archive files are altered. Temp DB and backups are removed on exit.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from PySide6.QtWidgets import QApplication

from .package_database import (
    prepare_package_draft, preview_package_import, apply_approved_packages,
)
from .package_tree_view import PackageTreeWindow


def _temporary_library(path: Path):
    with sqlite3.connect(path) as db:
        db.executescript('''
            PRAGMA foreign_keys=ON;
            PRAGMA user_version=1;
            CREATE TABLE games(id TEXT PRIMARY KEY, title TEXT NOT NULL);
            CREATE TABLE game_versions(
                id TEXT PRIMARY KEY, game_id TEXT NOT NULL REFERENCES games(id),
                platform TEXT NOT NULL, edition TEXT NOT NULL DEFAULT '',
                is_preferred INTEGER NOT NULL DEFAULT 0
            );
        ''')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', required=True, help='Master Archive CSV with package columns')
    args = parser.parse_args(argv)
    source = Path(args.source).expanduser().resolve(strict=True)
    with TemporaryDirectory(prefix='GAM_Package_Preview_') as folder:
        root = Path(folder)
        database = root/'temporary_packages.sqlite3'
        _temporary_library(database)
        draft = prepare_package_draft(source)
        preview = preview_package_import(draft, database)
        if not preview.ready:
            raise ValueError('Package associations require source review: ' + '; '.join(preview.conflicts))
        # Only the brand-new disposable database is populated. No user DB path
        # can be supplied to this demo.
        result = apply_approved_packages(draft, database, root/'backups',
                                         confirmed=True, create_missing_games=True)
        print(f'TEMPORARY PACKAGE PREVIEW: {result.created_packages} groups, '
              f'{result.linked_members} links, {result.created_games} new games')
        app = QApplication.instance() or QApplication([])
        window = PackageTreeWindow(database)
        window.show()
        return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
