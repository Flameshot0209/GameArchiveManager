"""Disposable end-to-end demo: actual game-import + collections transaction.

Uses ONLY the source rows that participate in multi-game relationships; it is
not a substitute for importing/approving the user's complete game spreadsheet.
The resulting SQLite DB is deleted when the viewer closes.
"""
from __future__ import annotations

import argparse
import csv
from pathlib import Path
from tempfile import TemporaryDirectory

from .package_intelligence import analyze_csv


def create_package_subset(source: str | Path, destination: str | Path) -> Path:
    """Write a temporary source CSV of precisely the package-related rows."""
    src = Path(source).expanduser().resolve(strict=True)
    dst = Path(destination).expanduser().resolve()
    if src == dst:
        raise ValueError('Never overwrite the original spreadsheet')
    report = analyze_csv(src)
    included = {r for p in report.proposals for r in p.source_rows}
    if not included or report.conflicts:
        raise ValueError('No safe multi-game source rows were found')
    with src.open('r',newline='',encoding='utf-8-sig') as inp:
        reader = csv.DictReader(inp)
        headers = reader.fieldnames
        entries = [dict(row) for number,row in enumerate(reader,2) if number in included]
    with dst.open('x',newline='',encoding='utf-8-sig') as out:
        writer = csv.DictWriter(out,fieldnames=headers)
        writer.writeheader()
        writer.writerows(entries)
    return dst


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description='Safe temporary multi-game import demonstration')
    parser.add_argument('--source',required=True,help='Original Master Archive CSV')
    args = parser.parse_args(argv)
    from PySide6.QtWidgets import QApplication
    from .database import LibraryDatabase
    from .digital import DigitalArchive
    from .physical import PhysicalCollection
    from .import_mapping import prepare_import
    from .transactional_import import ImportDecision
    from .package_import_coordinator import prepare_package_approval, execute_package_aware_import
    from .package_tree_view import PackageTreeWindow

    with TemporaryDirectory(prefix='GameArchiveManager_Package_Integrated_Demo_') as folder:
        root = Path(folder)
        src = create_package_subset(args.source,root/'package_only_subset.csv')
        db = root/'package_demo.sqlite3'
        LibraryDatabase(db).initialize()
        DigitalArchive(db).initialize()
        PhysicalCollection(db).initialize()
        prepared = prepare_import(src)
        preview = prepare_package_approval(prepared)
        if not preview.ready:
            raise RuntimeError('Package demo source cannot be safely mapped')
        decisions = [ImportDecision(row.source_row,'skip' if row.source_row in preview.collection_rows
                                    else 'create_game') for row in prepared.rows]
        result = execute_package_aware_import(
            prepared,decisions,database_path=db,backup_directory=root/'backups',
            confirmed=True,approve_packages=True)
        print(f'Packages: {result.created_packages}; Members: {result.linked_members}; '
              f'Standalone source games: {result.games.created_games}; '
              f'Additional package children: {result.package_created_games}')
        app=QApplication.instance() or QApplication([])
        window=PackageTreeWindow(db)
        window.setWindowTitle('Game Archive Manager — Integrated Package Import (Temporary Demo)')
        window.show()
        return app.exec()


if __name__ == '__main__':
    raise SystemExit(main())
