"""Safely activate Game Archive Manager Import Intelligence v0.2.0.

Preflights exact known source revisions and payload checksums. Makes backups of
all four originals in the OS temp directory, then replaces their code only.
Rollback restores the exact originals if any replacement fails. Never accesses
SQLite, users' game archives, or their CSV/XLSX inputs.
"""
from __future__ import annotations

from datetime import datetime
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[1]
LIBRARY = ROOT / 'src' / 'game_archive_manager' / 'library'
PAYLOAD = Path(__file__).with_name('import_intelligence_v020_payload')
EXPECTED_COMMIT = 'c7bcd61'
REVISIONS = {
    'auto_review.py': (
        '6388bb2d9b815330aa38a3866bc2007847427f7bc48246c13b8a6eea9aef36d8',
        '831011709c535e57954ef728f46da653f284199fcbaabf15657d00bd61f425c1',
    ),
    'import_mapping.py': (
        '930dbad9aee5a087af78bd6c36ed852612d2c808e2d483a243476e705a01bec1',
        '024029407bb9da5533a1aea10b27cd0acec9c4a309d10381ca7b0b2f944c5194',
    ),
    'import_review_view.py': (
        'daea7cb736c018d4c61227167341523b2dc3c191917db2e266a3c8e150ee5e42',
        '848020b3f19cf7ad5723c949e350a2af32fc34d5abd13c39f8ff7b9f94287eb8',
    ),
    'import_auto_review_gui.py': (
        '61b39ba7cab8a8c6e8e10793e8bd0cce53d43a91d6f8fcdcb6422e79f120a204',
        '79e395729205d6fe480722fc31287d670781eec6f6d7acb3b4328ed9fa71e6b3',
    ),
}


def digest(content: bytes) -> str:
    return sha256(content.decode('utf-8').replace('\r\n','\n').encode('utf-8')).hexdigest()


def validate_files(library: Path = LIBRARY, payload: Path = PAYLOAD) -> dict[Path, bytes]:
    updates = {}
    for name,(old_hash,new_hash) in REVISIONS.items():
        target = library / name
        replacement = payload / name
        if not target.is_file() or not replacement.is_file():
            raise RuntimeError(f'Missing required code file: {name}')
        old_bytes = target.read_bytes()
        new_bytes = replacement.read_bytes()
        if digest(old_bytes) != old_hash:
            raise RuntimeError(f'Unexpected installed version of {name}; no files changed.')
        if digest(new_bytes) != new_hash:
            raise RuntimeError(f'Invalid update payload for {name}; no files changed.')
        compile(new_bytes.decode('utf-8'), str(target), 'exec')
        updates[target] = new_bytes
    return updates


def activate(*, root: Path = ROOT, check_git: bool = True) -> Path:
    library = root / 'src/game_archive_manager/library'
    payload = root / 'tools/import_intelligence_v020_payload'
    if check_git:
        result = subprocess.run(['git','rev-parse','--short','HEAD'],cwd=root,
                                text=True,capture_output=True,check=True)
        if result.stdout.strip() != EXPECTED_COMMIT:
            raise RuntimeError(f'Expected Git checkpoint {EXPECTED_COMMIT}; nothing changed.')
        for name in ('auto_review.py','import_mapping.py','import_review_view.py'):
            relative = (library/name).relative_to(root)
            status = subprocess.run(['git','diff','--quiet','HEAD','--',str(relative)],cwd=root)
            if status.returncode != 0:
                raise RuntimeError(f'Committed source has local edits: {name}; nothing changed.')
    updates = validate_files(library, payload)  # ALL checks precede writes.
    backups = (Path(tempfile.gettempdir()) / 'GameArchiveManager' /
               'import_intelligence_v020_backups' /
               (datetime.now().strftime('%Y%m%d_%H%M%S_') + uuid.uuid4().hex[:10]))
    backups.mkdir(parents=True,exist_ok=False)
    originals = {}
    for target in updates:
        original = backups / target.name
        shutil.copy2(target, original)
        originals[target] = original
    changed = []
    try:
        for target,new_bytes in updates.items():
            temporary = target.with_name(target.name + '.intelligence.tmp')
            try:
                temporary.write_bytes(new_bytes)
                os.replace(temporary,target)
                changed.append(target)
            finally:
                temporary.unlink(missing_ok=True)
    except Exception:
        for target in reversed(changed):
            restore = target.with_name(target.name + '.intelligence.restore.tmp')
            try:
                shutil.copy2(originals[target],restore)
                os.replace(restore,target)
            finally:
                restore.unlink(missing_ok=True)
        raise
    return backups


def main():
    backup = activate()
    print('Import Intelligence v0.2.0 activated: improved matching, migration status interpretation, classification column.')
    print('Original source backups:',backup)
    print('No SQLite databases, spreadsheets, downloads, or archives were accessed.')
    print('Run the full pytest suite; do not commit until it passes on Windows.')


if __name__ == '__main__':
    main()
