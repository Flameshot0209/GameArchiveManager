"""Durable artwork sidecar development fixtures; never use production paths."""
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
import sqlite3

import pytest
from PySide6.QtGui import QColor

from game_archive_manager.library.persistent_artwork_cache import (
    PersistentArtworkCache, _snapshot,
)
from game_archive_manager.library.grid_preview import DEMO_GAMES
from game_archive_manager.library.local_artwork_cache import DisposableArtworkCache
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.grid_adapter import LibraryGridAdapter
from test_library_front_covers import qapp, grid, color
from test_library_tiles import pixel, placeholder
from test_local_artwork_cache import image_bytes, review, assign, count

NAMESPACE = "synthetic-library-a"


@pytest.fixture
def store(tmp_path):
    with PersistentArtworkCache.create(tmp_path.resolve(), NAMESPACE, development_mode=True) as cache:
        yield cache


def reopen(handle, namespace=NAMESPACE):
    return PersistentArtworkCache.open(handle, namespace, development_mode=True)


def state(path):
    with closing(sqlite3.connect(path)) as db:
        return _snapshot(db)


def test_reopen_history_deduplication_and_unique_exact_backups(qapp, store):
    initial = state(store._path)
    plan = review(store)
    assert "validated safety backup" in plan.as_text()
    assert "disposable" not in plan.as_text()
    first = assign(store, plan)
    backup1 = store.last_backup_path
    assert state(backup1) == initial
    assert count(store, "images") == 1
    before = state(store._path)
    assert assign(store, review(store)) == first
    assert store.last_backup_path == backup1
    assert len(list(store._path.parent.glob("pre_assignment.*.sqlite3"))) == 1
    store.close()
    handle = store.store
    assert handle.path.is_file() and backup1.is_file()
    with reopen(handle) as second:
        assert second.history("demo-v1") == (first,)
        assert second.load(DEMO_GAMES).images["demo-v1"].toImage().pixelColor(0,0).name() == "#ff0000"
        with pytest.raises(ValueError, match="another artwork session"):
            assign(second, plan)
        red = assign(second, review(second, vid="demo-v2"))
        assert red.image_sha256 == first.image_sha256
        backup2 = second.last_backup_path
        assert backup2 != backup1 and state(backup2) == before
        blue = assign(second, review(second, raw=image_bytes("blue")))
        assert blue.revision == 2
        assert count(second, "images") == 2
        assert second.history("demo-v1") == (first, blue)
        assert state(backup1) == initial and state(backup2) == before
    with reopen(handle) as third:
        assert third.history("demo-v1") == (first, blue)
        assert third.load(DEMO_GAMES).images["demo-v1"].toImage().pixelColor(0,0).name() == "#0000ff"
        assert third.load(DEMO_GAMES).images["demo-v2"].toImage().pixelColor(0,0).name() == "#ff0000"


def test_native_reopened_artwork_shared_views(qapp, grid, store):
    assign(store, review(store))
    assign(store, review(store, vid="demo-v2", raw=image_bytes("blue")))
    store.close()
    with reopen(store.store) as cache:
        before = cache._path.read_bytes()
        loaded = cache.load(DEMO_GAMES)
        grid.set_library(DEMO_GAMES, front_covers=loaded.images)
        grid.cover_toggle.setChecked(True)
        grid.show()
        qapp.processEvents()
        parent = grid.tree.topLevelItem(0)
        tile = grid.tiles.item(0)
        assert color(parent.icon(0)) == pixel(tile) == "#ff0000"
        grid.view_selector.setCurrentIndex(1)
        assert grid.tiles.preview_version(tile, "demo-v2")
        assert pixel(tile) == "#0000ff"
        assert color(parent.icon(0)) == "#ff0000"
        assert cache._path.read_bytes() == before


@pytest.mark.parametrize("flag", [False, 1, None])
def test_explicit_development_opt_in(tmp_path, store, flag):
    before = set(tmp_path.iterdir())
    with pytest.raises(PermissionError):
        PersistentArtworkCache.create(tmp_path.resolve(), NAMESPACE, development_mode=flag)
    with pytest.raises(PermissionError):
        PersistentArtworkCache.open(store.store, NAMESPACE, development_mode=flag)
    assert set(tmp_path.iterdir()) == before


def test_unique_store_and_namespace_mismatch(tmp_path, store):
    with PersistentArtworkCache.create(tmp_path.resolve(), "synthetic-b", development_mode=True) as other:
        assert other.store.path != store.store.path
        assert other.store.store_id != store.store.store_id
        raw = other._path.read_bytes()
        with pytest.raises(ValueError, match="namespace"):
            reopen(other.store)
        with pytest.raises(ValueError, match="identity or format"):
            reopen(replace(store.store, path=other._path))
        assert other._path.read_bytes() == raw


def test_closed_missing_or_foreign_path_never_recreated(store, tmp_path):
    handle = store.store
    store.close()
    with pytest.raises(RuntimeError, match="closed"):
        store.history("demo-v1")
    handle.path.unlink()
    with pytest.raises(ValueError, match="path"):
        reopen(handle)
    assert not handle.path.exists()
    with DisposableArtworkCache() as temporary:
        raw = temporary._path.read_bytes()
        with pytest.raises(ValueError, match="path"):
            reopen(replace(handle, path=temporary._path))
        assert temporary._path.read_bytes() == raw


@pytest.mark.parametrize("kind", ["application_id", "version", "identity", "schema", "damage", "gap"])
def test_reopen_refuses_tampered_store_without_writes(store, kind):
    assign(store, review(store))
    handle = store.store
    store.close()
    with closing(sqlite3.connect(handle.path)) as db, db:
        if kind == "application_id":
            db.execute("PRAGMA application_id=0")
        elif kind == "version":
            db.execute("PRAGMA user_version=2")
        elif kind == "identity":
            db.execute("UPDATE store_identity SET library_namespace='different'")
        elif kind == "schema":
            db.execute("CREATE TABLE extra (x)")
        elif kind == "damage":
            db.execute("UPDATE images SET png=?", (b"damaged",))
        else:
            db.execute("UPDATE assignments SET revision=3")
    raw = handle.path.read_bytes()
    with pytest.raises(ValueError):
        reopen(handle)
    assert handle.path.read_bytes() == raw


def test_hardlinked_store_refused(store, tmp_path):
    linked = tmp_path / "linked.sqlite3"
    linked.hardlink_to(store._path)
    try:
        with pytest.raises(ValueError, match="hard-linked"):
            reopen(store.store)
        with pytest.raises(ValueError, match="identity"):
            review(store)
    finally:
        linked.unlink()


def test_concurrent_review_and_unrelated_assignment(store):
    with reopen(store.store) as other:
        red = review(store)
        blue = review(other, raw=image_bytes("blue"))
        assign(store, red)
        before = state(store._path)
        with pytest.raises(ValueError, match="changed"):
            assign(other, blue)
        assert state(store._path) == before
        assert other.last_backup_path is None
        # A different version is independent, but its backup captures the current full store.
        second = review(other, vid="demo-v2")
        assign(store, review(store, raw=image_bytes("green")))
        before = state(store._path)
        assign(other, second)
        assert state(other.last_backup_path) == before


def test_changed_version_identity_not_silently_reused_after_reopen(qapp, store):
    first = assign(store, review(store))
    changed = deepcopy(DEMO_GAMES)
    changed[0]["versions"][0]["edition"] = "Collector Edition"
    with reopen(store.store) as other:
        loaded = other.load(changed)
        assert "demo-v1" not in loaded.images and "identity changed" in loaded.issues[0]
        new = assign(other, review(other, changed), changed)
        assert new.revision == 2 and other.history("demo-v1") == (first,new)
        assert count(other,"images") == 1


def test_backup_failure_prevents_write(store, monkeypatch):
    import game_archive_manager.library.persistent_artwork_cache as module
    plan = review(store)
    before = state(store._path)
    original = module._snapshot
    calls = 0
    def mismatch(db):
        nonlocal calls
        calls += 1
        result = original(db)
        return result if calls == 1 else ((), (), ())
    monkeypatch.setattr(module, "_snapshot", mismatch)
    with pytest.raises(ValueError, match="backup does not match"):
        assign(store, plan)
    assert state(store._path) == before
    assert store.last_backup_path is None
    assert not list(store._path.parent.glob("pre_assignment.*.sqlite3"))


def test_unexpected_mutation_rolled_back_and_valid_backup_retained(store, monkeypatch):
    assign(store, review(store))
    before = state(store._path)
    original = store._after_assignment
    def unexpected(db, checkpoint, result, png):
        db.execute("UPDATE assignments SET title='unexpected' WHERE version_id='demo-v1'")
        original(db, checkpoint, result, png)
    monkeypatch.setattr(store, "_after_assignment", unexpected)
    with pytest.raises(ValueError, match="unexpected store data"):
        assign(store, review(store, vid="demo-v2"))
    assert state(store._path) == before
    assert state(store.last_backup_path) == before


def test_fixture_library_database_untouched(qapp, tmp_path):
    path = tmp_path / "library.sqlite3"
    lib = LibraryDatabase(path)
    lib.initialize()
    gid = lib.create_game("Synthetic Quest", "DS")
    vid = lib.list_versions(gid)[0]["id"]
    raw = path.read_bytes()
    records = LibraryGridAdapter(path).load()
    with PersistentArtworkCache.create(tmp_path.resolve(), NAMESPACE, development_mode=True) as cache:
        assign(cache, review(cache, records, vid), records)
        handle = cache.store
    with reopen(handle) as cache:
        assert vid in cache.load(LibraryGridAdapter(path).load()).images
    assert path.read_bytes() == raw
