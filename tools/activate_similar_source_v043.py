"""Guarded patch for secured Game Archive Manager v0.4.2 GUI source.

Use --check-only to validate both the original source and new patch. No project
source/database/source CSV/archive files are changed during preflight.
"""
from __future__ import annotations
import argparse
import hashlib
import os
from pathlib import Path
import shutil
import sys
from datetime import datetime, timezone

ORIGINAL = '31c4d762280aa974c30a22fab9a512dff55e66810fec40bc49321c94dba16fc1'


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check-only', action='store_true')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    relative = Path('src/game_archive_manager/library/import_auto_review_gui.py')
    target = root / relative
    payload = root / 'tools/similar_review_v043_payload' / relative
    helper = root / 'src/game_archive_manager/library/similarity_bulk.py'
    if not target.is_file() or digest(target) != ORIGINAL:
        raise RuntimeError('GUI source differs from v0.4.2. Do not overwrite or commit.\n'
                           'Installed source: '+str(target))
    if not payload.is_file() or not helper.is_file():
        raise FileNotFoundError('Missing v0.4.3 update file or helper')
    if 'approve_similar_as_separate' not in payload.read_text(encoding='utf-8'):
        raise RuntimeError('Invalid GUI payload')
    if args.check_only:
        print('Preflight passed. Existing GUI source and new files validated; nothing modified.')
        return
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')
    backup_root = Path.home() / 'GameArchiveManager-SourceBackups' / f'similar_source_v043_{stamp}'
    backup = backup_root / relative
    backup.parent.mkdir(parents=True, exist_ok=False)
    shutil.copy2(target, backup)
    if digest(backup) != ORIGINAL:
        raise RuntimeError('Backup verification failed; source was not replaced')
    temp = target.with_name(target.name+'.v043.new')
    try:
        shutil.copyfile(payload, temp)
        if digest(temp) != digest(payload):
            raise RuntimeError('Staged patch verification failed')
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    print('v0.4.3 similar-title review controls installed.')
    print('Original source backup:', backup_root)
    print('No SQLite databases, spreadsheets, or game archives modified.')

if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, OSError, ValueError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        raise SystemExit(1)
