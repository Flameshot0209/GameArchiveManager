"""Durable registry tests use only newly created synthetic SQLite sidecars."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3

import pytest

from game_archive_manager.library.drive_identity import (
    ArchiveLocation, VolumeObservation, VolumeSnapshot, VolumeState,
)
from game_archive_manager.library.persistent_drive_registry import (
    DriveRegistryStore, PersistentDriveRegistry,
)

A = "01234567-89ab-4cde-8012-3456789abcde"
B = "11234567-89ab-4cde-8012-3456789abcde"
C = "21234567-89ab-4cde-8012-3456789abcde"
D, E, F = "D:\\", "E:\\", "F:\\"
SCOPE = "synthetic-host/library-v1"


def snapshot(*rows, complete=True):
    return VolumeSnapshot(tuple(VolumeObservation(*row) for row in rows), complete)


@pytest.fixture
def registry(tmp_path):
    handle = PersistentDriveRegistry.create(tmp_path.resolve(), SCOPE, development_mode=True)
    yield handle
    handle.close()


def reopen(registry):
    return PersistentDriveRegistry.open(registry.store, SCOPE, development_mode=True)


def register(registry, observation):
    return registry.confirm(registry.preview(observation), confirmed=True)


def backup_rows(registry):
    return sorted(registry.store.path.parent.glob("pre_registration.*.sqlite3"))


def test_create_preview_confirm_and_reopen_historical_only(registry):
    assert registry.latest().revision == 0
    assert registry.latest().known_volumes == ()
    before = registry.store.path.read_bytes()
    observation = snapshot((A, (D,), "Archive"))
    preview = registry.preview(observation)
    assert preview.changed
    assert registry.store.path.read_bytes() == before
    assert not backup_rows(registry)
    result = registry.confirm(preview, confirmed=True)
    assert result.changed and result.revision.revision == 1
    assert result.backup_path.is_file()
    with closing(sqlite3.connect(result.backup_path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT revision FROM registry_revisions").fetchall() == [(0,)]
    registry.close()
    reopened = reopen(registry)
    try:
        assert reopened.latest() == result.revision
        row = reopened.view().status_for(A)
        assert row.state is VolumeState.UNKNOWN
        assert row.current_roots == ()
        assert row.known.last_roots == (D,)
        assert reopened.view().resolve_candidates(ArchiveLocation(A, "Game.iso")) == ()
        assert reopened.view(observation).status_for(A).state is VolumeState.ONLINE
    finally:
        reopened.close()


def test_reused_letters_and_reconnect_preserve_known_identities(registry):
    register(registry, snapshot((A, (D,), "Archive")))
    result = register(registry, snapshot((B, (D,), "Archive")))
    assert result.revision.revision == 2
    assert {v.volume_id for v in result.revision.known_volumes} == {A, B}
    assert {v.last_roots for v in result.revision.known_volumes} == {(D,)}
    view = registry.view(snapshot((B, (D,), "Archive")))
    assert view.status_for(A).state is VolumeState.OFFLINE
    assert view.resolve_candidates(ArchiveLocation(A, "Game.iso")) == ()
    new = snapshot((A, (F,), "Renamed"), (B, (D,), "Archive"))
    register(registry, new)
    assert registry.view(new).resolve_candidates(ArchiveLocation(A, "Game.iso")) == (F + "Game.iso",)
    assert registry.history()[1].known_volumes[0].last_roots == (D,)
    assert registry.latest().known_volumes[0].last_roots == (F,)
    assert len(backup_rows(registry)) == 3


def test_incomplete_detection_never_writes_or_removes_history(registry):
    register(registry, snapshot((A, (D,), "Archive")))
    before = registry.store.path.read_bytes()
    backups = backup_rows(registry)
    incomplete = snapshot((B, (E,), "New"), complete=False)
    with pytest.raises(ValueError, match="complete"):
        registry.preview(incomplete)
    assert registry.view(incomplete).status_for(A).state is VolumeState.UNKNOWN
    assert registry.store.path.read_bytes() == before
    assert backup_rows(registry) == backups


def test_absence_and_identical_observation_are_no_ops(registry):
    register(registry, snapshot((A, (D,), "Archive")))
    before = registry.store.path.read_bytes()
    backups = backup_rows(registry)
    for observation in (snapshot(), snapshot((A, (D,), "Archive"))):
        result = register(registry, observation)
        assert not result.changed and result.backup_path is None
        assert result.revision.revision == 1
    assert registry.store.path.read_bytes() == before
    assert backup_rows(registry) == backups


def test_letterless_observation_keeps_previous_root_as_history(registry):
    register(registry, snapshot((A, (D,), "Archive")))
    updated = snapshot((A, (), "Renamed"))
    result = register(registry, updated)
    assert result.revision.known_volumes[0].last_roots == (D,)
    assert result.revision.known_volumes[0].label == "Renamed"
    assert registry.view(updated).status_for(A).state is VolumeState.NO_DRIVE_LETTER
    assert registry.view(updated).resolve_candidates(ArchiveLocation(A, "Game.iso")) == ()


@pytest.mark.parametrize("value", [False, 1, None, "yes"])
def test_registration_requires_explicit_confirmation(registry, value):
    preview = registry.preview(snapshot((A, (D,), "Archive")))
    before = registry.store.path.read_bytes()
    with pytest.raises(PermissionError):
        registry.confirm(preview, confirmed=value)
    assert registry.store.path.read_bytes() == before
    assert not backup_rows(registry)


def test_rejects_forged_superseded_and_already_used_previews(registry):
    first = registry.preview(snapshot((A, (D,), "Archive")))
    with pytest.raises(ValueError, match="issued review"):
        registry.confirm(replace(first), confirmed=True)
    second = registry.preview(snapshot((B, (E,), "Other")))
    with pytest.raises(ValueError, match="issued review"):
        registry.confirm(first, confirmed=True)
    registry.confirm(second, confirmed=True)
    with pytest.raises(ValueError, match="issued review"):
        registry.confirm(second, confirmed=True)
    assert registry.latest().revision == 1


def test_concurrent_handles_reject_stale_preview(registry):
    other = reopen(registry)
    try:
        preview = registry.preview(snapshot((A, (D,), "Archive")))
        register(other, snapshot((B, (E,), "Other")))
        before = registry.store.path.read_bytes()
        backups = backup_rows(registry)
        with pytest.raises(ValueError, match="stale"):
            registry.confirm(preview, confirmed=True)
        assert registry.store.path.read_bytes() == before
        assert backup_rows(registry) == backups
        register(registry, snapshot((A, (D,), "Archive")))
        assert registry.latest().revision == 2
        assert {v.volume_id for v in registry.latest().known_volumes} == {A, B}
    finally:
        other.close()


def test_preview_is_bound_to_exact_handle(registry):
    other = reopen(registry)
    try:
        preview = registry.preview(snapshot((A, (D,), "Archive")))
        with pytest.raises(ValueError, match="issued review"):
            other.confirm(preview, confirmed=True)
        assert registry.latest().revision == 0
    finally:
        other.close()


def test_backup_failure_refuses_write(registry, monkeypatch):
    before = registry.store.path.read_bytes()
    preview = registry.preview(snapshot((A, (D,), "Archive")))

    def fail(_):
        raise OSError("synthetic backup failure")

    monkeypatch.setattr(registry, "_backup", fail)
    with pytest.raises(OSError, match="backup failure"):
        registry.confirm(preview, confirmed=True)
    assert registry.store.path.read_bytes() == before
    assert registry.latest().revision == 0


def test_failure_after_insert_rolls_back_and_preserves_backup(registry, monkeypatch):
    before = registry.store.path.read_bytes()
    preview = registry.preview(snapshot((A, (D,), "Archive")))
    original = registry._read

    def fail_on_new_revision(db):
        rows = original(db)
        if rows[-1].revision == 1:
            raise ValueError("synthetic post-insert failure")
        return rows

    monkeypatch.setattr(registry, "_read", fail_on_new_revision)
    with pytest.raises(ValueError, match="post-insert failure"):
        registry.confirm(preview, confirmed=True)
    assert registry.store.path.read_bytes() == before
    assert registry.latest().revision == 0
    assert len(backup_rows(registry)) == 1


def test_scope_and_store_id_and_development_gate(registry, tmp_path):
    before = registry.store.path.read_bytes()
    with pytest.raises(PermissionError):
        PersistentDriveRegistry.create(tmp_path.resolve(), SCOPE)
    with pytest.raises(PermissionError):
        PersistentDriveRegistry.open(registry.store, SCOPE)
    with pytest.raises(ValueError, match="matching scope"):
        PersistentDriveRegistry.open(registry.store, "other", development_mode=True)
    forged = replace(registry.store, store_id="a" * 32)
    with pytest.raises(ValueError, match="identity"):
        PersistentDriveRegistry.open(forged, SCOPE, development_mode=True)
    assert registry.store.path.read_bytes() == before


def test_create_is_unique_and_never_adopts_existing_file(tmp_path):
    root = tmp_path.resolve()
    original = root / "known_volumes.sqlite3"
    original.write_bytes(b"original unrelated bytes")
    one = PersistentDriveRegistry.create(root, SCOPE, development_mode=True)
    two = PersistentDriveRegistry.create(root, SCOPE, development_mode=True)
    try:
        assert one.store.path != two.store.path
        assert one.store.store_id != two.store.store_id
        assert original.read_bytes() == b"original unrelated bytes"
        forged = DriveRegistryStore(original, one.store.store_id, SCOPE)
        with pytest.raises(ValueError, match="path"):
            PersistentDriveRegistry.open(forged, SCOPE, development_mode=True)
    finally:
        one.close()
        two.close()


@pytest.mark.parametrize("sql", [
    "UPDATE store_identity SET scope='other'",
    "CREATE TABLE unexpected (value TEXT)",
    "DELETE FROM registry_revisions WHERE revision=0",
    "UPDATE registry_revisions SET volumes_json='[invalid'",
    "UPDATE registry_revisions SET recorded_at='not a date'",
])
def test_corrupted_registry_refuses_read_and_does_not_repair(registry, sql):
    with closing(sqlite3.connect(registry.store.path)) as db, db:
        db.execute(sql)
    before = registry.store.path.read_bytes()
    with pytest.raises(ValueError):
        registry.history()
    with pytest.raises(ValueError):
        reopen(registry)
    assert registry.store.path.read_bytes() == before
    assert not backup_rows(registry)


def test_closed_handle_cannot_read_or_confirm(registry):
    preview = registry.preview(snapshot((A, (D,), "Archive")))
    registry.close()
    with pytest.raises(RuntimeError, match="closed"):
        registry.history()
    with pytest.raises(ValueError, match="issued review"):
        registry.confirm(preview, confirmed=True)
