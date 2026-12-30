"""Guarded v0.4.1 source patch for punctuation titles and package Auto Review.

Run from the project root using its Python environment. This installer never
opens a database, spreadsheet, or game archive. Check-only has no side effects.
"""
from __future__ import annotations

import argparse
from datetime import datetime
from hashlib import sha256
from pathlib import Path
import shutil
import sys
from uuid import uuid4

FILES = {
    'src/game_archive_manager/library/import_mapping.py':
        '024029407bb9da5533a1aea10b27cd0acec9c4a309d10381ca7b0b2f944c5194',
    'src/game_archive_manager/library/import_auto_review_gui.py':
        '85f4410f3f767176b8801ea6c13b67385fecfc63aa5574084900d974fcffa97b',
    'tests/test_package_integrated_gui.py':
        '70c959c66c2afc504c06345fe153385c484903e7992c34d571c74bbba54f21e0',
}


def digest(contents: bytes) -> str:
    # On Windows, Git may checkout a text file with CRLF. Allow *only* line-
    # ending differences; any code/content difference is rejected.
    return sha256(contents.replace(b'\r\n', b'\n')).hexdigest()


def main() -> int:
    args = argparse.ArgumentParser()
    args.add_argument('--check-only', action='store_true')
    options = args.parse_args()
    root = Path(__file__).resolve().parents[1]
    payload = root / 'tools' / 'package_review_v041_payload'
    current = {}
    replacements = {}
    for relative, original_digest in FILES.items():
        destination = root / relative
        candidate = payload / relative
        if not destination.is_file() or destination.is_symlink():
            raise RuntimeError('Missing or linked project file: ' + relative)
        if not candidate.is_file() or candidate.is_symlink():
            raise RuntimeError('Missing or linked package payload: ' + relative)
        old, new = destination.read_bytes(), candidate.read_bytes()
        if digest(old) != original_digest:
            raise RuntimeError('Project file changed since v0.4.0; refusing to overwrite: ' + relative)
        if old == new:
            raise RuntimeError('Update already installed or no change: ' + relative)
        current[relative], replacements[relative] = old, new

    for relative in ('tests/test_import_package_autodecision_v041.py',
                     'tests/test_import_package_auto_gui_v041.py'):
        candidate = root / relative
        if not candidate.is_file() or candidate.is_symlink():
            raise RuntimeError('New regression test missing: ' + relative)

    print('Validated 3 source baselines and both regression files.')
    if options.check_only:
        print('Preflight succeeded; no source files changed.')
        return 0

    backups = Path.home() / 'GameArchiveManager-SourceBackups' / (
        'package_review_v041_' + datetime.now().strftime('%Y%m%d_%H%M%S_') + uuid4().hex[:8])
    backups.mkdir(parents=True, exist_ok=False)
    try:
        for relative, original in current.items():
            save = backups / relative
            save.parent.mkdir(parents=True, exist_ok=True)
            save.write_bytes(original)
        # Each update uses atomic replace. If any write fails, restore every
        # validated original from the in-memory bytes.
        touched = []
        try:
            for relative, replacement in replacements.items():
                dest = root / relative
                tmp = dest.with_name(dest.name + '.' + uuid4().hex + '.pending')
                try:
                    tmp.write_bytes(replacement)
                    tmp.replace(dest)
                    touched.append(relative)
                finally:
                    tmp.unlink(missing_ok=True)
        except BaseException:
            for relative in reversed(touched):
                dest = root / relative
                restore = dest.with_name(dest.name + '.' + uuid4().hex + '.restore')
                try:
                    restore.write_bytes(current[relative])
                    restore.replace(dest)
                finally:
                    restore.unlink(missing_ok=True)
            raise
    except BaseException:
        print('Update failed. Original sources preserved in', backups, file=sys.stderr)
        raise

    print('Package Auto Review & Steins;Gate fix v0.4.1 applied successfully.')
    print('Original sources backed up to:', backups)
    print('No databases, spreadsheets, archives, or downloaded files were touched.')
    return 0


if __name__ == '__main__':
    try:
        raise SystemExit(main())
    except (OSError, RuntimeError, ValueError) as exc:
        print('Update canceled:', exc, file=sys.stderr)
        raise SystemExit(2)
