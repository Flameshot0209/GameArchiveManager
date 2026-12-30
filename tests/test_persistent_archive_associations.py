"""Persistent association acceptance uses only disposable libraries and files."""
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
import sys

import pytest

from game_archive_manager.library.archive_association_review import ArchiveReviewSession
from game_archive_manager.library.archive_inventory import InventoryScope, inventory_archives
from game_archive_manager.library.archive_match_catalog import read_match_catalog
from game_archive_manager.library.archive_path_evidence import PathMetadata
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.drive_identity import VolumeObservation, VolumeSnapshot, reconcile_volumes
from game_archive_manager.library.persistent_archive_associations import PersistentArchiveAssociations
from game_archive_manager.library.windows_archive_inventory import _NativeInventoryApi, inventory_windows_archives

VOL = "01234567-89ab-4cde-8012-3456789abcde"
SCOPE = InventoryScope("D:\\Archive", VOL, (".iso", ".zip"))
NAMESPACE = "synthetic-association-library"


class Provider:
    def __init__(self, names=("Game.iso", "Unknown.zip")):
        self.names = names
        self.calls = []
        self.rows = {
            "D:\\": PathMetadata(VOL, "drive", "directory", False),
            SCOPE.directory: PathMetadata(VOL, "directory", "directory", False),
        }
        for name in names:
            self.rows[SCOPE.directory + "\\" + name] = PathMetadata(VOL, name, "file", False, 3, "stamp")

    def root_volume_id(self, root):
        self.calls.append(("root", root))
        return VOL

    def inspect_component(self, path):
        self.calls.append(("inspect", path))
        return self.rows[path]

    def children(self, directory):
        self.calls.append(("children", directory))
        yield from self.names


def current():
    return reconcile_volumes((), VolumeSnapshot((VolumeObservation(VOL, ("D:\\",)),), True))


@pytest.fixture
def store(tmp_path):
    root = tmp_path.resolve()
    library = root / "SyntheticLibrary.sqlite3"
    lib = LibraryDatabase(library)
    lib.initialize()
    lib.create_game("Game", "PS2")
    lib.create_game("Other", "PS2")
    service = PersistentArchiveAssociations.create(root, library, NAMESPACE, development_mode=True)
    yield service
    service.close()


def review(store, provider, *, scope=SCOPE, view=None):
    view = current() if view is None else view
    inv = (inventory_archives(view, scope, provider=provider, authorized=True) if provider is not None
           else inventory_windows_archives(view, scope, native_inventory_authorized=True))
    session = ArchiveReviewSession(inv, read_match_catalog(store.store.library_path), platform="PS2")
    for item in session.items:
        path = item.match.archive.observed_path
        if item.match.suggestions:
            session.approve(path, item.match.suggestions[0].target, reason="Reviewed", confirmed=True)
        else:
            session.defer(path, reason="Identify later")
    return session


def save(store, provider):
    return store.confirm(store.preview(review(store, provider)), view=current(),
                         provider=provider, inventory_authorized=True, confirmed=True)


def reopen(store):
    return PersistentArchiveAssociations.open(store.store, NAMESPACE, development_mode=True)


def backups(store):
    return sorted(store.store.path.parent.glob("pre_association.*.sqlite3"))


def test_create_preview_confirm_backup_reopen_and_refresh(store):
    library_before = store.store.library_path.read_bytes()
    before = store.store.path.read_bytes()
    provider = Provider()
    session = review(store, provider)
    preview = store.preview(session)
    assert store.history() == () and store.store.path.read_bytes() == before and not backups(store)
    provider.calls.clear()
    result = store.confirm(preview, view=current(), provider=provider,
                           inventory_authorized=True, confirmed=True)
    assert ("children", SCOPE.directory) in provider.calls
    assert result.saved.revision == 1 and result.saved.plan == preview.plan
    assert result.backup_path.is_file() and session.closed
    assert {d.action for d in result.saved.plan.decisions} == {"approve", "defer"}
    assert len(store.registered_locations()) == 1
    with closing(sqlite3.connect(result.backup_path.as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("SELECT COUNT(*) FROM review_history").fetchone() == (0,)
    with pytest.raises(ValueError, match="current issued"):
        store.confirm(preview, view=current(), provider=provider, inventory_authorized=True, confirmed=True)
    store.close()
    handle = reopen(store)
    try:
        assert handle.history() == (result.saved,)
        assert handle.registered_locations()[0].relative_path == "Archive\\Game.iso"
        assert store.store.library_path.read_bytes() == library_before
    finally:
        handle.close()


@pytest.mark.parametrize("kwargs", [
    {"confirmed": False, "inventory_authorized": True},
    {"confirmed": True, "inventory_authorized": False},
    {"confirmed": 1, "inventory_authorized": True},
])
def test_explicit_confirmation_before_provider_access(store, kwargs):
    provider = Provider()
    preview = store.preview(review(store, provider))
    before = store.store.path.read_bytes()
    provider.calls.clear()
    with pytest.raises(PermissionError):
        store.confirm(preview, view=current(), provider=provider, **kwargs)
    assert not provider.calls and not backups(store) and store.store.path.read_bytes() == before


@pytest.mark.parametrize("change", ["size_bytes", "modified_token", "file_id", "missing", "new_file"])
def test_fresh_inventory_change_refuses_without_writes(store, change):
    provider = Provider()
    preview = store.preview(review(store, provider))
    path = SCOPE.directory + "\\Game.iso"
    if change == "missing":
        provider.names = ("Unknown.zip",)
    elif change == "new_file":
        provider.names += ("Other.iso",)
        provider.rows[SCOPE.directory + "\\Other.iso"] = PathMetadata(VOL, "new", "file", False, 3, "stamp")
    else:
        provider.rows[path] = replace(provider.rows[path], **{change: 4 if change == "size_bytes" else "changed"})
    before = store.store.path.read_bytes()
    with pytest.raises(ValueError, match="evidence changed"):
        store.confirm(preview, view=current(), provider=provider, inventory_authorized=True, confirmed=True)
    assert store.store.path.read_bytes() == before and not backups(store)


def test_catalog_change_refuses_before_inventory(store):
    provider = Provider()
    preview = store.preview(review(store, provider))
    with closing(sqlite3.connect(store.store.library_path)) as db, db:
        db.execute("UPDATE games SET title='Changed' WHERE title='Game'")
    provider.calls.clear()
    with pytest.raises(ValueError, match="catalog evidence changed"):
        store.confirm(preview, view=current(), provider=provider, inventory_authorized=True, confirmed=True)
    assert not provider.calls and not store.history() and not backups(store)


def test_foreign_superseded_and_modified_review_refused(store):
    p = Provider()
    first = store.preview(review(store, p))
    session = review(store, p)
    second = store.preview(session)
    for bad in (first, replace(second)):
        with pytest.raises(ValueError, match="current issued"):
            store.confirm(bad, view=current(), provider=p, inventory_authorized=True, confirmed=True)
    session.skip(second.plan.decisions[0].path, reason="Changed decision")
    with pytest.raises(ValueError, match="stale"):
        store.confirm(second, view=current(), provider=p, inventory_authorized=True, confirmed=True)
    assert not store.history()


def test_concurrent_history_change_and_duplicate_location_no_overwrite(store):
    provider = Provider()
    preview = store.preview(review(store, provider))
    second = reopen(store)
    try:
        save(second, provider)
        with pytest.raises(ValueError, match="history changed"):
            store.confirm(preview, view=current(), provider=provider, inventory_authorized=True, confirmed=True)
        saved = save(store, provider)
        assert saved.saved.revision == 2 and len(store.registered_locations()) == 1
        assert len(backups(store)) == 2
        provider.rows[SCOPE.directory + "\\Game.iso"] = replace(
            provider.rows[SCOPE.directory + "\\Game.iso"], file_id="replacement")
        with pytest.raises(ValueError, match="Existing archive location conflicts"):
            store.preview(review(store, provider))
        assert len(store.history()) == 2
    finally:
        second.close()


def test_cross_session_physical_identity_conflict(store):
    a = Provider(("Game.iso",))
    save(store, a)
    b = Provider(("Other.iso",))
    b.rows[SCOPE.directory + "\\Other.iso"] = replace(
        b.rows[SCOPE.directory + "\\Other.iso"], file_id="Game.iso")
    with pytest.raises(ValueError, match="Existing physical file conflicts"):
        store.preview(review(store, b))
    assert len(store.history()) == 1


def test_empty_inventory_no_write_or_backup(store):
    provider = Provider(())
    before = store.store.path.read_bytes()
    result = save(store, provider)
    assert result.saved is None and result.backup_path is None
    assert store.store.path.read_bytes() == before and not backups(store)


def test_backup_failure_refuses_write(store, monkeypatch):
    provider = Provider()
    preview = store.preview(review(store, provider))
    before = store.store.path.read_bytes()
    def fail(history):
        raise OSError("synthetic backup failure")
    monkeypatch.setattr(store, "_backup", fail)
    with pytest.raises(OSError, match="backup failure"):
        store.confirm(preview, view=current(), provider=provider, inventory_authorized=True, confirmed=True)
    assert store.store.path.read_bytes() == before and not store.history()


def test_post_insert_failure_rolls_back_and_preserves_backup(store, monkeypatch):
    provider = Provider()
    preview = store.preview(review(store, provider))
    original = store._read
    def fail(db):
        rows = original(db)
        if rows:
            raise ValueError("synthetic post-insert failure")
        return rows
    monkeypatch.setattr(store, "_read", fail)
    with pytest.raises(ValueError, match="post-insert"):
        store.confirm(preview, view=current(), provider=provider, inventory_authorized=True, confirmed=True)
    assert store.history() == () and len(backups(store)) == 1


def test_store_scope_identity_and_development_gate(store):
    with pytest.raises(PermissionError):
        PersistentArchiveAssociations.open(store.store, NAMESPACE)
    for descriptor, scope in ((store.store, "wrong"), (replace(store.store, store_id="0"*32), NAMESPACE)):
        with pytest.raises(ValueError):
            PersistentArchiveAssociations.open(descriptor, scope, development_mode=True)


def test_corrupt_historical_review_refused(store):
    save(store, Provider())
    with closing(sqlite3.connect(store.store.path)) as db, db:
        db.execute("UPDATE review_history SET payload_json='{}'")
    with pytest.raises(ValueError, match="Invalid stored"):
        reopen(store)


def test_library_file_replacement_refused(store):
    path = store.store.library_path
    renamed = path.with_name("Original.sqlite3")
    path.rename(renamed)
    path.write_bytes(renamed.read_bytes())
    with pytest.raises(ValueError, match="library file identity"):
        store.history()


def test_create_refuses_library_outside_explicit_fixture_root(store, tmp_path):
    elsewhere = tmp_path / "OtherFixture"
    elsewhere.mkdir()
    with pytest.raises(ValueError, match="inside"):
        PersistentArchiveAssociations.create(elsewhere.resolve(), store.store.library_path,
                                            NAMESPACE, development_mode=True)


@pytest.mark.skipif(sys.platform != "win32", reason="Native Windows fixture only")
def test_native_end_to_end_persistence_and_changed_file_refusal(store):
    directory = store.store.fixture_root / "SyntheticArchives"
    directory.mkdir()
    file = directory / "Game.iso"
    file.write_bytes(b"synthetic data")
    api = _NativeInventoryApi()
    mode = api.begin()
    try:
        root = str(directory)[:3].upper()
        volume = api.root_volume_id(root)
    finally:
        api.end(mode)
    view = reconcile_volumes((), VolumeSnapshot((VolumeObservation(volume, (root,)),), True))
    scope = InventoryScope(str(directory), volume, (".iso",))
    before = store.store.library_path.read_bytes()
    session = review(store, None, scope=scope, view=view)
    result = store.confirm(store.preview(session), view=view, inventory_authorized=True, confirmed=True)
    assert len(result.saved.plan.approvals) == 1
    assert store.registered_locations()[0].volume_id == volume
    fresh = store.preview(review(store, None, scope=scope, view=view))
    file.write_bytes(b"changed synthetic data")
    with pytest.raises(ValueError, match="evidence changed"):
        store.confirm(fresh, view=view, inventory_authorized=True, confirmed=True)
    assert len(store.history()) == 1 and store.store.library_path.read_bytes() == before


def test_same_revision_changed_history_refused(store):
    provider = Provider()
    save(store, provider)
    preview = store.preview(review(store, provider))
    # Simulate an external, structurally valid but different historical row.
    with closing(sqlite3.connect(store.store.path)) as db, db:
        db.execute("UPDATE review_history SET recorded_at='2020-01-01T00:00:00+00:00'")
    with pytest.raises(ValueError, match="history changed"):
        store.confirm(preview, view=current(), provider=provider, inventory_authorized=True, confirmed=True)
    assert len(store.history()) == 1 and len(backups(store)) == 1
