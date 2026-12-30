"""Guarded v0.4.4 patch: merge similar-title approvals into Auto Review.

Expected input: tested v0.4.3 project. The three exact targets are verified
before any source edits; all originals are backed up outside the repository.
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
        'ed856c439ef0a0aac463b57eb5c70b78dd2448940c573cfed0a95362f5806b73',
    'src/game_archive_manager/library/import_workflow_view.py':
        '20b98207cc438bf3a620aaab1672915715668c5f308c77ac603a27782f69d61a',
    'tests/test_bulk_similarity_gui_v043.py':
        '8f9fa694b80c4ba58ade15c57c8d0ce2070b732a43c915d001815de4860fc719',
}

def digest(file: Path) -> str:
    return hashlib.sha256(file.read_bytes()).hexdigest()

def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument('--check-only', action='store_true')
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    payload = root / 'tools' / 'unified_review_v044_payload'
    replacement = {}
    for name, expected_sha in BASELINES.items():
        target, new = root / name, payload / name
        if not target.is_file() or digest(target) != expected_sha:
            raise RuntimeError(f'Unexpected installed v0.4.3 source: {name}; refusing replacement')
        if not new.is_file():
            raise FileNotFoundError(f'Missing update payload: {new}')
        if new.read_bytes() == target.read_bytes():
            raise RuntimeError(f'Unchanged or invalid update: {name}')
        replacement[name] = (target, new)
    gui = replacement['src/game_archive_manager/library/import_auto_review_gui.py'][1].read_text(encoding='utf-8')
    window = replacement['src/game_archive_manager/library/import_workflow_view.py'][1].read_text(encoding='utf-8')
    if ('self._approve_clean_similar_during_scan(draft, report)' not in gui or
            'self.similar_button' in gui or
            'Collection containers mapped: {mapped}' not in window):
        raise RuntimeError('Update payload failed structural validation')
    fresh_test = root / 'tests/test_auto_review_unified_v044.py'
    if not fresh_test.is_file():
        raise FileNotFoundError(f'Missing new regression test: {fresh_test}')
    if args.check_only:
        print('Preflight OK: three exact v0.4.3 sources and update payloads verified.')
        print('No source files, databases, or archives changed.')
        return
    stamp = datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')
    backup_root = Path.home() / 'GameArchiveManager-SourceBackups' / f'unified_auto_review_v044_{stamp}'
    staged = []
    swapped = []
    try:
        # Verify all backups before starting any replacements.
        for name, (target, new) in replacement.items():
            backup = backup_root / name
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, backup)
            if digest(backup) != BASELINES[name]:
                raise RuntimeError(f'Backup verification failed: {name}')
            temp = target.with_name(target.name + '.v044.new')
            if temp.exists():
                raise RuntimeError(f'Staged temp file already exists: {temp}')
            shutil.copyfile(new, temp)
            if digest(temp) != digest(new):
                raise RuntimeError(f'Staged replacement verification failed: {name}')
            staged.append((name, target, temp, backup))
        for name, target, temp, backup in staged:
            os.replace(temp, target)
            swapped.append((name, target, backup))
    except Exception:
        for name, target, backup in reversed(swapped):
            shutil.copy2(backup, target)
        raise
    finally:
        for _, _, temp, _ in staged:
            temp.unlink(missing_ok=True)
    print('Unified Auto Review v0.4.4 applied successfully.')
    print('Verified source backups:', backup_root)
    print('No SQLite databases, source spreadsheets, or game archives were modified.')

if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, OSError, ValueError) as exc:
        print(f'ERROR: {exc}', file=sys.stderr)
        raise SystemExit(1)
