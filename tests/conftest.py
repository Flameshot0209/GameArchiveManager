"""Test environment configuration and optional historical Master Archive fixture."""

import os
from pathlib import Path
import stat

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

MASTER_ARCHIVE_ENV = "GAM_MASTER_ARCHIVE_TEST_CSV"
_LEGACY_MASTER_SOURCE = Path("/mnt/data/Master Archive - All Games.csv")
_MASTER_LIMIT = 16 * 1024 * 1024


def _copy_master_archive_source(tmp_path, configured, legacy_source=_LEGACY_MASTER_SOURCE):
    """Copy explicit source bytes to an isolated test directory, never write the source.

    Missing implicit historical input is optional; an explicitly configured
    invalid or changed input is a failure, not a skip.
    """
    if configured is not None:
        source = Path(configured)
        if not configured or not source.is_absolute() or not source.is_file():
            raise ValueError("Configured Master Archive test CSV must be an absolute existing file.")
    else:
        source = legacy_source
        if not source.is_file():
            return None

    def signature(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    before = source.stat()
    if not stat.S_ISREG(before.st_mode) or not 0 < before.st_size <= _MASTER_LIMIT:
        raise ValueError("Master Archive test source must be a non-empty, bounded regular file.")
    with source.open("rb") as handle:
        if signature(os.fstat(handle.fileno())) != signature(before):
            raise ValueError("Master Archive test source changed before read.")
        raw = handle.read(_MASTER_LIMIT + 1)
        if signature(os.fstat(handle.fileno())) != signature(before):
            raise ValueError("Master Archive test source changed during read.")
    if len(raw) != before.st_size or signature(source.stat()) != signature(before):
        raise ValueError("Master Archive test source changed during read.")
    # Use a newly allocated pytest directory and exclusive creation; tests
    # receive only the disposable copy, never the original path.
    snapshot = tmp_path / "Master Archive - All Games.csv"
    with snapshot.open("xb") as handle:
        handle.write(raw)
    if snapshot.read_bytes() != raw:
        raise ValueError("Master Archive test source snapshot differs.")
    return snapshot


@pytest.fixture
def master_archive_test_csv(tmp_path):
    snapshot = _copy_master_archive_source(tmp_path, os.environ.get(MASTER_ARCHIVE_ENV))
    if snapshot is None:
        pytest.skip(f"Historical Master Archive CSV not available; set {MASTER_ARCHIVE_ENV} to its absolute path.")
    return snapshot
