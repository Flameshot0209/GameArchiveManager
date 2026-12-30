"""Hash-guarded, atomic-ish patch for console identity update v0.4.2.

Reads and verifies exact previously delivered source baselines before replacing
three implementation files. Backups are outside this Git repository. Does NOT
open user databases or source CSVs and refuses unexpected local modifications.
"""
from __future__ import annotations

import argparse
from datetime import datetime
from hashlib import sha256
from pathlib import Path
import shutil
import sys


ROOT = Path(__file__).resolve().parents[1]
TARGETS = (
    'src/game_archive_manager/library/import_auto_review_gui.py',
    'src/game_archive_manager/library/import_workflow_view.py',
    'src/game_archive_manager/library/package_import_coordinator.py',
)
# These digests belong to the v0.4.1 auto-review GUI, v0.4.0 workflow GUI,
# and v0.4.0 package coordinator from the previously delivered update packages.
BASELINES = {
    'src/game_archive_manager/library/import_auto_review_gui.py':'01dfd3bb5d061f72e7b81f225562330bc57e3b36a102bd9e6197213b5b441c4d',
    'src/game_archive_manager/library/import_workflow_view.py':'c84c4f4c90df4840461ce91fe481d77345835a8fad3d4f344453506e1e08715b',
    'src/game_archive_manager/library/package_import_coordinator.py':'2e633d76cb0ca92635b62c421ef3b384f0777bc72d49a7387f876b321ea75b12',
}
PAYLOAD_DIGESTS = {
    'src/game_archive_manager/library/import_auto_review_gui.py':'31c4d762280aa974c30a22fab9a512dff55e66810fec40bc49321c94dba16fc1',
    'src/game_archive_manager/library/import_workflow_view.py':'20b98207cc438bf3a620aaab1672915715668c5f308c77ac603a27782f69d61a',
    'src/game_archive_manager/library/package_import_coordinator.py':'37ab0dbdb5b5755cbd43cece0e13a4c2b5ab988cb8caa97e324b11d5ae5b31f6',
}


def digest(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def preflight() -> tuple[tuple[Path,Path],...]:
    validated=[]
    for rel in TARGETS:
        target=ROOT/rel
        payload=ROOT/'tools/cross_console_v042_payload'/rel
        if not target.is_file() or not payload.is_file():
            raise FileNotFoundError(f'Missing source or patch payload: {rel}')
        if digest(target) != BASELINES[rel]:
            raise RuntimeError(f'Unexpected current source; refusing to overwrite: {rel}')
        if digest(payload) != PAYLOAD_DIGESTS[rel]:
            raise RuntimeError(f'Unexpected update payload: {rel}')
        validated.append((target,payload))
    for rel in ('src/game_archive_manager/library/cross_console_identity.py',
                'tests/test_cross_console_identity_v042.py',
                'tests/test_cross_console_gui_v042.py'):
        if not (ROOT/rel).is_file():
            raise FileNotFoundError(f'Install package is incomplete: {rel}')
    return tuple(validated)


def apply():
    validated=preflight()
    stamp=datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    backup_dir=Path.home()/'GameArchiveManager-SourceBackups'/f'cross_console_v042_{stamp}'
    backup_dir.mkdir(parents=True,exist_ok=False)
    replacements=[]
    for target,payload in validated:
        original_copy=backup_dir/target.name
        shutil.copy2(target,original_copy)
        if digest(original_copy)!=digest(target):
            raise RuntimeError('Backup integrity check failed; no sources changed')
        replacements.append((target,payload,original_copy))
    done=[]
    try:
        for target,payload,backup in replacements:
            temporary=target.with_name(target.name+'.v042pending')
            if temporary.exists():
                raise RuntimeError(f'Unexpected temporary file: {temporary}')
            try:
                shutil.copy2(payload,temporary)
                if digest(temporary)!=PAYLOAD_DIGESTS[str(target.relative_to(ROOT)).replace('\\','/')]:
                    raise RuntimeError('Copy integrity check failed')
                temporary.replace(target)
                done.append((target,backup))
            finally:
                if temporary.exists():temporary.unlink()
        print('Cross-Console Identity v0.4.2 applied successfully.')
        print('Original source backups:',backup_dir)
        print('No database, spreadsheet, or game archive was modified.')
    except BaseException:
        for target,backup in reversed(done):
            shutil.copy2(backup,target)
        raise


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--check-only',action='store_true')
    args=parser.parse_args()
    try:
        preflight()
        print('Verified three existing source baselines and replacement payloads.')
        if args.check_only:
            print('Preflight successful; no files changed.')
        else:
            apply()
    except Exception as e:
        print(f'Update stopped: {e}',file=sys.stderr)
        return 1
    return 0


if __name__=='__main__':
    sys.exit(main())
