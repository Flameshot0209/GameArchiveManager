"""Safely install Package Import Integration v0.4.0 on verified Git milestone 6ba4bba.

No databases, original CSV/XLSX, or archive/game files are modified here.
The exact four previously committed source modules are backed up outside the
project before a guarded atomic replacement. On error, originals are restored.
"""
from __future__ import annotations

import argparse
from datetime import datetime
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
PAYLOAD = ROOT/'tools'/'package_integration_v040_payload'
EXPECTED_HEAD = '6ba4bba'
BASELINES = {'src/game_archive_manager/library/transactional_import.py': '562ac9018730aa6dbe40e48bc900aee9c5edeb56a8583821ae357ec10a6012d6', 'src/game_archive_manager/library/import_workflow_view.py': 'f20b5edbca058e1947f260bbd97bf2d5e9def144c4ea047cc84fdef55796049b', 'src/game_archive_manager/library/import_auto_review_gui.py': '79e395729205d6fe480722fc31287d670781eec6f6d7acb3b4328ed9fa71e6b3', 'src/game_archive_manager/library/connected_view.py': 'b0cd4952cf8defe1b9e4151221748d1d797d43cc93dc5bf9a3fd22e189c2d37f'}


def digest(data: bytes) -> str:
    # Git on Windows may replace LF with CRLF; the intended source is identical.
    return sha256(data.replace(b'\r\n',b'\n')).hexdigest()


def verify() -> dict[Path, bytes]:
    check = subprocess.run(['git','rev-parse','--short','HEAD'],cwd=ROOT,
                           capture_output=True,text=True,check=True)
    if check.stdout.strip() != EXPECTED_HEAD:
        raise RuntimeError('Unexpected Git checkpoint; expected '+EXPECTED_HEAD)
    expected_files = set(BASELINES)
    active=[]
    for relative,baseline in BASELINES.items():
        target=ROOT/relative
        payload=PAYLOAD/relative
        if not target.is_file() or not payload.is_file():
            raise RuntimeError('Missing required source/payload: '+relative)
        if digest(target.read_bytes())!=baseline:
            raise RuntimeError('Source baseline differs, refusing to overwrite: '+relative)
        if digest(payload.read_bytes())==baseline:
            raise RuntimeError('Payload did not change: '+relative)
        active.append(target)
    check = subprocess.run(['git','diff','--quiet','HEAD','--',*expected_files],cwd=ROOT)
    if check.returncode != 0:
        raise RuntimeError('Tracked source files are not clean relative to Git')
    # No database paths are processed by this installer, only known source modules.
    return {ROOT/relative:(PAYLOAD/relative).read_bytes() for relative in BASELINES}


def install():
    proposed=verify()
    dest=ROOT.parent/'GameArchiveManager-SourceBackups'/(
        'package_import_v040_'+datetime.now().strftime('%Y%m%d_%H%M%S_%f'))
    dest.mkdir(parents=True,exist_ok=False)
    backup={}
    for target in proposed:
        name=target.relative_to(ROOT)
        safe=dest/name
        safe.parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(target,safe)
        backup[target]=safe
    replaced=[]
    try:
        for target,new_bytes in proposed.items():
            temp=target.with_name(target.name+'.package_v040.tmp')
            if temp.exists():
                raise RuntimeError('Temporary patch file already exists: '+str(temp))
            try:
                temp.write_bytes(new_bytes)
                os.replace(temp,target)
            finally:
                temp.unlink(missing_ok=True)
            replaced.append(target)
    except BaseException:
        for target in reversed(replaced):
            shutil.copy2(backup[target],target)
        raise
    print('Package Import Integration v0.4.0 applied successfully.')
    print('Four original modules backed up at:',dest)
    print('No databases, game archives, or source spreadsheets were changed.')


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument('--check-only',action='store_true')
    args=parser.parse_args()
    if args.check_only:
        verify()
        print('Preflight succeeded; original sources unchanged.')
    else:
        install()

if __name__=='__main__':
    try:main()
    except Exception as e:
        print('ABORTED:',e,file=sys.stderr)
        raise SystemExit(1)
