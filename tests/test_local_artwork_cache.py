"""Synthetic local artwork storage and exact version assignment acceptance."""
from copy import deepcopy
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import sqlite3
import struct

import pytest
from PySide6.QtCore import QBuffer, QIODevice
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication

from game_archive_manager.library.local_artwork_cache import DisposableArtworkCache
from game_archive_manager.library.grid_preview import DEMO_GAMES
from game_archive_manager.library.connected_view import ConnectedLibraryPanel
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.grid_adapter import LibraryGridAdapter
from game_archive_manager.library.tile_view import _PREFERRED, _DISPLAYED
from test_library_front_covers import qapp, grid, color
from test_library_tiles import pixel, placeholder


def image_bytes(color_name="red", width=120, height=180, fmt="PNG", text=None):
    image = QImage(width, height, QImage.Format.Format_ARGB32)
    image.fill(QColor(color_name))
    if text:
        image.setText("Comment", text)
    buf = QBuffer()
    assert buf.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buf, fmt)
    return bytes(buf.data())


@pytest.fixture
def cache():
    with DisposableArtworkCache() as cache:
        yield cache


def review(cache, games=DEMO_GAMES, vid="demo-v1", raw=None, label="cover.png"):
    return cache.preview_assignment(games, vid, image_bytes() if raw is None else raw,
                                    source_label=label)


def assign(cache, plan, games=DEMO_GAMES, **flags):
    return cache.assign(games, plan, **{
        "confirmed": True, "front_cover_confirmed": True, "rights_confirmed": True, **flags})


def count(cache, table):
    with closing(sqlite3.connect(cache._path)) as db:
        return db.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


def test_read_only_review_and_content_deduplication(qapp, cache):
    raw = image_bytes()
    before = cache._path.read_bytes()
    first = review(cache, raw=raw)
    assert cache._path.read_bytes() == before
    assert first.prior is None and first.source_sha256 == sha256(raw).hexdigest()
    assert first.version.version_id == "demo-v1"
    assert first.width == 120 and first.height == 180
    assert "REVIEW ONLY" in first.as_text() and "Version ID: demo-v1" in first.as_text()
    assert cache.preview_image(first).toImage().pixelColor(0,0).name() == "#ff0000"
    assert cache._path.read_bytes() == before
    result = assign(cache, first)
    assert result.revision == 1 and cache.history("demo-v1") == (result,)
    assert assign(cache, review(cache,raw=raw)) == result
    assert count(cache, "assignments") == 1
    second = assign(cache, review(cache,vid="demo-v2",raw=raw))
    assert second.image_sha256 == result.image_sha256
    assert count(cache,"images") == 1 and count(cache,"assignments") == 2
    before = cache._path.read_bytes()
    loaded = cache.load(DEMO_GAMES)
    assert loaded.issues == ()
    assert set(loaded.images) == {"demo-v1","demo-v2"}
    loaded.images["demo-v1"].fill(QColor("green"))
    assert loaded.images["demo-v2"].toImage().pixelColor(0,0).name() == "#ff0000"
    assert cache.load(DEMO_GAMES).images["demo-v1"].toImage().pixelColor(0,0).name() == "#ff0000"
    assert cache._path.read_bytes() == before


def test_replacement_keeps_history_and_stale_review_refused(qapp,cache):
    old = assign(cache,review(cache))
    blue = review(cache,raw=image_bytes("blue"),label="blue.png")
    green = review(cache,raw=image_bytes("green"),label="green.png")
    assert blue.prior == old and old.image_sha256 in blue.as_text()
    new = assign(cache,blue)
    assert new.revision == 2 and cache.history("demo-v1") == (old,new)
    before = cache._path.read_bytes()
    with pytest.raises(ValueError,match="changed"):
        assign(cache,green)
    assert cache._path.read_bytes() == before
    assert count(cache,"images") == 2
    assert cache.load(DEMO_GAMES).images["demo-v1"].toImage().pixelColor(0,0).name() == "#0000ff"


@pytest.mark.parametrize("flag", ["confirmed","front_cover_confirmed","rights_confirmed"])
@pytest.mark.parametrize("value",[False,1])
def test_requires_exact_confirmation(cache,flag,value):
    plan = review(cache)
    before = cache._path.read_bytes()
    with pytest.raises(PermissionError):
        assign(cache,plan,**{flag:value})
    assert cache._path.read_bytes() == before


@pytest.mark.parametrize("kind",["title","platform","edition","owner","missing"])
def test_identity_changes_require_new_review(qapp,cache,kind):
    plan = review(cache)
    original = assign(cache,plan)
    changed = deepcopy(DEMO_GAMES)
    if kind == "title":
        changed[0]["title"] = "Renamed game"
    elif kind == "platform":
        changed[0]["versions"][0]["platform"] = "Wii"
    elif kind == "edition":
        changed[0]["versions"][0]["edition"] = "Collector Edition"
    elif kind == "owner":
        changed[1]["versions"].append(changed[0]["versions"].pop(0))
    else:
        changed[0]["versions"].pop(0)
    loaded = cache.load(changed)
    assert "demo-v1" not in loaded.images
    assert bool(loaded.issues) == (kind != "missing")
    with pytest.raises(ValueError):
        assign(cache,plan,changed)
    assert cache.history("demo-v1") == (original,)
    if kind != "missing":
        new = assign(cache,review(cache,changed),changed)
        assert new.revision == 2
        assert "demo-v1" in cache.load(changed).images
        assert count(cache,"images") == 1


def test_preference_and_status_changes_do_not_change_artwork_identity(qapp,cache):
    assign(cache,review(cache))
    changed = deepcopy(DEMO_GAMES)
    changed[0]["versions"][0].update(is_preferred=False,verified=False,physical_copies=99)
    changed[0]["versions"][1]["is_preferred"] = True
    assert "demo-v1" in cache.load(changed).images


@pytest.mark.parametrize("raw", [b"",b"not an image",b"<svg xmlns='http://www.w3.org/2000/svg'/>",b"GIF89a"])
def test_reject_invalid_or_unsupported_image_bytes(cache,raw):
    before = cache._path.read_bytes()
    with pytest.raises(ValueError):
        review(cache,raw=raw)
    assert cache._path.read_bytes() == before


def test_dimension_and_byte_limits(cache,monkeypatch):
    import game_archive_manager.library.local_artwork_cache as module
    raw = image_bytes(width=121,height=180)
    monkeypatch.setattr(module,"_MAX_DIMENSION",180)
    monkeypatch.setattr(module,"_MAX_PIXELS",120*180)
    with pytest.raises(ValueError,match="dimensions"):
        review(cache,raw=raw)
    monkeypatch.setattr(module,"_MAX_BYTES",len(raw)-1)
    with pytest.raises(ValueError,match="byte limit"):
        review(cache,raw=raw)


@pytest.mark.parametrize("fmt",["PNG","JPEG"])
def test_normalized_image_bounds_and_metadata_removal(qapp,cache,fmt):
    raw = image_bytes(width=900,height=1350,fmt=fmt,text="Synthetic private metadata")
    plan = review(cache,raw=raw,label="source."+fmt.lower())
    assert (plan.width,plan.height) == (480,720)
    assign(cache,plan)
    with closing(sqlite3.connect(cache._path)) as db:
        blob = db.execute("SELECT png FROM images").fetchone()[0]
    normalized = QImage.fromData(blob)
    assert not normalized.isNull()
    assert not normalized.textKeys()
    assert blob.startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.parametrize("label",["","../cover.png","C:\\cover.png","bad\nlabel"])
def test_reject_source_paths_and_invalid_labels(cache,label):
    with pytest.raises(ValueError,match="label"):
        review(cache,label=label)


def test_duplicate_and_unknown_stable_ids_fail_closed(cache):
    duplicate = deepcopy(DEMO_GAMES)
    duplicate[1]["versions"][0]["id"] = "demo-v1"
    with pytest.raises(ValueError,match="Duplicate version"):
        review(cache,duplicate)
    with pytest.raises(ValueError,match="exact version"):
        review(cache,vid="unknown")
    with pytest.raises(ValueError,match="Duplicate logical"):
        review(cache,[DEMO_GAMES[0],DEMO_GAMES[0]])


def test_cross_session_and_forged_review_rejected(cache):
    plan = review(cache)
    with DisposableArtworkCache() as other:
        with pytest.raises(ValueError,match="another"):
            assign(other,plan)
    with pytest.raises(ValueError,match="changed"):
        assign(cache,replace(plan,image_sha256="0"*64))
    assert count(cache,"assignments") == count(cache,"images") == 0


def test_transaction_rollback_on_failed_postcondition(cache,monkeypatch):
    plan = review(cache)
    original = cache._history
    def fail_after_insert(db,vid):
        rows = original(db,vid)
        if rows:
            raise RuntimeError("Injected failure after insert")
        return rows
    monkeypatch.setattr(cache,"_history",fail_after_insert)
    with pytest.raises(RuntimeError,match="Injected"):
        assign(cache,plan)
    assert count(cache,"assignments") == count(cache,"images") == 0


def test_corrupt_image_isolated_and_cannot_be_overwritten_silently(qapp,cache):
    first = assign(cache,review(cache))
    assign(cache,review(cache,vid="demo-v2",raw=image_bytes("blue")))
    with closing(sqlite3.connect(cache._path)) as db,db:
        db.execute("UPDATE images SET png=? WHERE digest=?",(b"corrupt",first.image_sha256))
    before = cache._path.read_bytes()
    loaded = cache.load(DEMO_GAMES)
    assert set(loaded.images) == {"demo-v2"}
    assert "damaged" in loaded.issues[0] and "demo-v1" in loaded.issues[0]
    with pytest.raises(ValueError,match="digest"):
        assign(cache,review(cache))
    assert cache._path.read_bytes() == before


def test_changed_schema_and_replaced_file_refused(cache):
    with closing(sqlite3.connect(cache._path)) as db,db:
        db.execute("CREATE TABLE unexpected (x)")
    with pytest.raises(ValueError,match="schema"):
        review(cache)


def test_cache_cleanup_and_closed_session():
    with DisposableArtworkCache() as cache:
        root = cache._path.parent
        plan = review(cache)
        assign(cache,plan)
        assert root.is_dir()
    assert not root.exists()
    with pytest.raises(RuntimeError,match="closed"):
        cache.history("demo-v1")


def test_cached_art_shared_in_both_views_and_preview(qapp,grid,cache):
    assign(cache,review(cache))
    assign(cache,review(cache,vid="demo-v2",raw=image_bytes("blue")))
    loaded = cache.load(DEMO_GAMES)
    grid.set_library(DEMO_GAMES,front_covers=loaded.images)
    grid.cover_toggle.setChecked(True)
    parent = grid.tree.topLevelItem(0)
    item = grid.tiles.item(0)
    assert pixel(item) == color(parent.icon(0)) == "#ff0000"
    assert grid.tiles.preview_version(item,"demo-v2")
    assert pixel(item) == "#0000ff" and item.data(_PREFERRED) == "demo-v1"
    assert item.data(_DISPLAYED) == "demo-v2"
    assert color(parent.icon(0)) == "#ff0000"
    parent.setExpanded(True)
    assert color(parent.child(1).icon(0)) == "#0000ff"
    assert cache.history("demo-v1")[0].revision == 1


def test_connected_library_bytes_unchanged(qapp,cache,tmp_path):
    path = tmp_path / "library.sqlite3"
    lib = LibraryDatabase(path)
    lib.initialize()
    gid = lib.create_game("Sample Quest","DS")
    vid = lib.list_versions(gid)[0]["id"]
    raw = path.read_bytes()
    records = LibraryGridAdapter(path).load()
    assign(cache,review(cache,records,vid),records)
    panel = ConnectedLibraryPanel(development_path=tmp_path / "unused.sqlite3")
    try:
        assert panel.open_database(path)
        panel.grid.set_front_covers(cache.load(records).images)
        assert pixel(panel.grid.tiles.item(0)) == "#ff0000"
        assert panel.refresh()
        assert pixel(panel.grid.tiles.item(0)) == placeholder()
        panel.grid.set_front_covers(cache.load(LibraryGridAdapter(path).load()).images)
        assert pixel(panel.grid.tiles.item(0)) == "#ff0000"
        assert path.read_bytes() == raw
    finally:
        panel.close()
