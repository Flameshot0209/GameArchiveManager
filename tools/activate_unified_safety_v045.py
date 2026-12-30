"""Guarded v0.4.5 hotfix for v0.4.4's unsafe source-only similarity approvals.

Requires the exact versions of import_auto_review_gui.py from v0.4.4 and
similarity_bulk.py from v0.4.3. No SQLite or archive files are modified.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import shutil
import sys

BASELINES = {
    'src/game_archive_manager/library/import_auto_review_gui.py':
        '8d0c2ea20984311b9f4cecea2a064ba89049adb890d901bf05a77f954bfa29bb',
    'src/game_archive_manager/library/similarity_bulk.py':
        'df8c3a4d8036c8519d67ec18f82e4997dad98760ea6bb3317b568f6b653c1ad7',
}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--check-only', action='store_true')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    payload_root = root / 'tools' / 'unified_safety_v045_payload'
    replacements = {}
    for relative, checksum in BASELINES.items():
        target, replacement = root / relative, payload_root / relative
        if not target.is_file() or sha256(target) != checksum:
            raise RuntimeError(f'Installed file does not match the required v0.4.4 baseline: {relative}')
        if not replacement.is_file():
            raise FileNotFoundError(f'Missing hotfix payload: {replacement}')
        if sha256(replacement) == checksum:
            raise RuntimeError(f'Hotfix source is unchanged: {relative}')
        replacements[relative] = (target, replacement)

    gui_source = replacements['src/game_archive_manager/library/import_auto_review_gui.py'][1].read_text('utf-8')
    helper_source = replacements['src/game_archive_manager/library/similarity_bulk.py'][1].read_text('utf-8')
    if ('existing_games=draft.existing_games' not in gui_source or
            'protected_source_identities' not in helper_source or
            'canonical in existing_titles' not in helper_source):
        raise RuntimeError('Unexpected hotfix contents; refusing installation')
    if not (root / 'tests' / 'test_similarity_safety_v045.py').is_file():
        raise FileNotFoundError('Missing v0.4.5 regression tests')

    if args.check_only:
        print('Preflight passed: exact v0.4.4/v0.4.3 source baselines and hotfix payloads verified.')
        print('No application files, databases, or archived games changed.')
        return

    stamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')
    backup_root = Path.home() / 'GameArchiveManager-SourceBackups' / f'unified_safety_v045_{stamp}'
    staged = []
    swapped = []
    try:
        # Back up and verify BOTH originals before replacing EITHER original.
        for name, (target, replacement) in replacements.items():
            backup = backup_root / name
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, backup)
            if sha256(backup) != BASELINES[name]:
                raise RuntimeError(f'Backup validation failed: {name}')
            temporary = target.with_name(target.name + '.v045.new')
            if temporary.exists():
                raise RuntimeError(f'Staging file already exists: {temporary}')
            shutil.copyfile(replacement, temporary)
            if sha256(temporary) != sha256(replacement):
                raise RuntimeError(f'Hotfix staging validation failed: {name}')
            staged.append((target, backup, temporary))
        for target, backup, temporary in staged:
            os.replace(temporary, target)
            swapped.append((target, backup))
    except Exception:
        for target, backup in reversed(swapped):
            shutil.copy2(backup, target)
        raise
    finally:
        for target, backup, temporary in staged:
            temporary.unlink(missing_ok=True)

    print('Unified Auto Review safety hotfix v0.4.5 applied successfully.')
    print('Verified source backups:', backup_root)
    print('No SQLite database, spreadsheet, or game archive was modified.')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        raise SystemExit(1)
