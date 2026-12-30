"""Guarded Package Identity v0.1.1 update.

Only patches six individually fingerprinted project files. A verified backup of
original bytes is kept OUTSIDE the Git project. A failed mid-apply write rolls
back the already replaced project files. No game SQLite or source CSV is read or
modified by this installer.

Run: python tools/activate_package_identity_v011.py
Optional: python tools/activate_package_identity_v011.py --check-only
"""
from __future__ import annotations

import argparse
from datetime import datetime
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
PAYLOAD = ROOT / 'tools' / 'package_identity_v011_payload'

# Baselines are exact sources from the two successfully tested previous ZIPs.
# The hash check also accepts Windows CRLF conversions of otherwise identical files.
EXPECTED = {
    'src/game_archive_manager/library/package_intelligence.py': '65d3fe02940f22dca9a65920d305da1ef44df15e82966f97c3ef2c5621632320',
    'src/game_archive_manager/library/package_database.py': '104374f9f8ff20490dc13e9a0e71c25329513dd94e4249eb28a4d77e368a0144',
    'src/game_archive_manager/library/package_tree_view.py': 'd24084244ee3637a682baf0146be5e8df36051c724bbb4d43d086ad4ac53a861',
    'tests/test_package_intelligence.py': '8384d8a4e84f49098332e0499f6edd822d2bb37bd2913464600662868ea15bab',
    'tests/test_package_database.py': '1e8a04fa5d092bc40979dab116aa323d3dbf93cc780d2e7248fade376bccebff',
    'tests/test_package_tree_view.py': '8f3f10cb46f82bd15edacb4ad38f3a1612fdd2425b3a353d67746a35605f299f',
}


def _normalized_hash(content: bytes) -> str:
    return sha256(content.replace(b'\r\n', b'\n')).hexdigest()


def _atomic_write(path: Path, content: bytes) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix='.gam_identity_', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--check-only', action='store_true')
    args = ap.parse_args(argv)
    result = subprocess.run(['git','rev-parse','--short','HEAD'], cwd=ROOT,
                            capture_output=True, text=True, check=True)
    if result.stdout.strip() != 'dd28025':
        raise RuntimeError('Unexpected Git checkpoint; expected dd28025. No files changed.')

    originals = {}
    replacements = {}
    for relative, fingerprint in EXPECTED.items():
        destination = ROOT / relative
        payload = PAYLOAD / relative
        if not destination.is_file() or not payload.is_file():
            raise RuntimeError(f'Missing project file or payload: {relative}')
        old = destination.read_bytes()
        if _normalized_hash(old) != fingerprint:
            raise RuntimeError(f'Unexpected source contents; refusing overwrite: {relative}')
        new = payload.read_bytes()
        if not new or new == old:
            raise RuntimeError(f'Empty or unchanged update payload: {relative}')
        originals[relative] = old
        replacements[relative] = new

    print(f'Validated {len(EXPECTED)} exact source baselines and payloads.')
    if args.check_only:
        print('Preflight succeeded; no source files changed.')
        return 0

    stamp = datetime.now().strftime('%Y%m%d_%H%M%S_%f')
    backup = Path.home()/'GameArchiveManager-SourceBackups'/f'package_identity_v011_{stamp}'
    backup.mkdir(parents=True, exist_ok=False)
    for relative, old in originals.items():
        path = backup/relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(old)
        if path.read_bytes() != old:
            raise RuntimeError(f'Backup validation failed for {relative}; no source files changed')
    updated = []
    try:
        for relative, new in replacements.items():
            destination = ROOT/relative
            _atomic_write(destination, new)
            updated.append(relative)
            if destination.read_bytes() != new:
                raise RuntimeError(f'Written file does not match payload: {relative}')
    except BaseException:
        for relative in reversed(updated):
            _atomic_write(ROOT/relative, originals[relative])
        raise
    print('Package Identity v0.1.1 applied successfully.')
    print('Original source backups saved at:', backup)
    print('No databases, source spreadsheets, or game archives were changed.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
