"""Pending-source bridge over disposable library databases, never real game paths."""
from dataclasses import replace
from pathlib import Path
import sqlite3

import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.pending_download_review import (
    read_pending_snapshot, review_pending_sources,
)
from game_archive_manager.library.source_selection import SourceRequest
from test_archive_match_catalog import library, execute, aliases, package
from test_source_selection import POLICY, candidate


def capture(path, platform="PS2"):
    return read_pending_snapshot(path, platform=platform, development_mode=True)


def statuses(snap):
    return {row.version.version_id: row.status for row in snap.rows}


def test_pending_requires_digital_module_and_preferred_console(library):
    path, gid, vid, special, portable, second, second_vid = library
    before = path.read_bytes()
    missing = capture(path)
    assert not missing.digital_records_available
    assert statuses(missing) == {vid: "digital_status_unknown", special: "not_preferred",
                                 second_vid: "digital_status_unknown"}
    assert not missing.pending_version_ids and path.read_bytes() == before
    DigitalArchive(path).initialize()
    before = path.read_bytes()
    snapshot = capture(path)
    assert snapshot.digital_records_available
    assert snapshot.pending_version_ids == (vid, second_vid)
    assert statuses(snapshot)[special] == "not_preferred"
    assert statuses(capture(path, "PSP")) == {portable: "not_preferred"}
    assert path.read_bytes() == before


def test_historical_verified_not_requeued_even_if_file_missing(library, tmp_path):
    path, gid, vid, special, portable, second, second_vid = library
    archive = DigitalArchive(path)
    archive.initialize()
    archive.mark_imported_verified(vid)
    file = tmp_path / "generated.bin"
    file.write_bytes(b"generated")
    archive.verify_file(second_vid, file)
    file.unlink()
    before = path.read_bytes()
    snap = capture(path)
    assert not snap.pending_version_ids
    assert statuses(snap)[vid] == "historical_verified_imported"
    assert statuses(snap)[second_vid] == "historical_verified_application"
    assert path.read_bytes() == before
    with pytest.raises(ValueError, match="pending"):
        review_pending_sources(snap, SourceRequest(vid), POLICY, (), development_mode=True)


def test_package_members_require_review_and_keep_ids(library):
    path, _, vid, _, _, _, second_vid = library
    DigitalArchive(path).initialize()
    package(path, (vid, second_vid))
    before = path.read_bytes()
    snap = capture(path)
    assert not snap.pending_version_ids
    assert statuses(snap)[vid] == statuses(snap)[second_vid] == "package_review_required"
    assert next(row for row in snap.rows if row.version.version_id == vid).package_ids == ("p",)
    assert path.read_bytes() == before


def test_source_selection_uses_exact_snapshot_and_scoped_alias(library):
    path, gid, vid, special, portable, second, second_vid = library
    DigitalArchive(path).initialize()
    aliases(path)
    execute(path, "INSERT INTO game_title_aliases VALUES ('a',?,'Old Game','PS2','date')", (gid,))
    before = path.read_bytes()
    snap = capture(path, "ps2")
    item = candidate(title="Old Game")
    review = review_pending_sources(snap, SourceRequest(vid), POLICY, (item,),
                                    development_mode=True)
    assert review.recommended is item
    assert path.read_bytes() == before
    with pytest.raises(ValueError, match="pending"):
        review_pending_sources(snap, SourceRequest(special), POLICY, (item,),
                               development_mode=True)
    with pytest.raises(ValueError, match="console"):
        review_pending_sources(snap, SourceRequest(vid), replace(POLICY, platform="PSP"),
                               (item,), development_mode=True)
    LibraryDatabase(path).set_preferred_version(gid, special)
    current = capture(path)
    assert vid in snap.pending_version_ids and vid not in current.pending_version_ids
    assert special in current.pending_version_ids
    with pytest.raises(ValueError, match="pending"):
        review_pending_sources(current, SourceRequest(vid), POLICY, (item,),
                               development_mode=True)


def test_explicit_opt_in_and_missing_path(tmp_path):
    missing = tmp_path / "missing.sqlite"
    with pytest.raises(PermissionError):
        read_pending_snapshot(missing, platform="PS2", development_mode=1)
    with pytest.raises(FileNotFoundError):
        capture(missing)
    assert not missing.exists()
    with pytest.raises(PermissionError):
        review_pending_sources(None, None, None, ())


@pytest.mark.parametrize("sql,reason", [
    ("CREATE VIEW digital_records AS SELECT id FROM games", "ordinary"),
    ("CREATE TABLE digital_records (version_id TEXT PRIMARY KEY)", "Incompatible"),
])
def test_foreign_digital_schema_fails_closed(library, sql, reason):
    path = library[0]
    execute(path, sql)
    before = path.read_bytes()
    with pytest.raises(ValueError, match=reason):
        capture(path)
    assert path.read_bytes() == before


def test_orphaned_digital_record_refused(library):
    path = library[0]
    DigitalArchive(path).initialize()
    execute(path, "INSERT INTO digital_records(version_id,origin) VALUES ('missing','imported')")
    before = path.read_bytes()
    with pytest.raises(ValueError, match="historical digital"):
        capture(path)
    assert path.read_bytes() == before


def test_single_read_transaction_no_archive_probes(library, monkeypatch):
    path = library[0]
    DigitalArchive(path).initialize()
    before = path.read_bytes()
    original = sqlite3.connect
    traces = []
    def connect(database, *args, **kwargs):
        assert database.endswith("?mode=ro") and kwargs["uri"] is True
        db = original(database, *args, **kwargs)
        db.set_trace_callback(traces.append)
        return db
    monkeypatch.setattr(sqlite3, "connect", connect)
    capture(path)
    assert traces.count("BEGIN") == traces.count("ROLLBACK") == 1
    assert "PRAGMA query_only=ON" in traces
    assert not any(s.upper().startswith(("CREATE ", "INSERT ", "UPDATE ", "DELETE ", "ALTER "))
                   for s in traces)
    assert path.read_bytes() == before
