"""Isolated cross-edition cloning, never the owner's actual data."""
from pathlib import Path
import sqlite3

import pytest

from game_archive_manager.application_startup import open_session, initialize_library
from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.core.library_clone import stage_closed_library_clone, install_with_portable_clone
from game_archive_manager.core.portable_bootstrap import package_use_lock
from game_archive_manager.library.application_title_storage import ApplicationTitleStorage, read_editor_receipt
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.application_artwork_cache import ApplicationArtworkCache
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from test_local_artwork_cache import qapp, image_bytes


def parents(tmp_path, mode="standard"):
    src, dst = tmp_path / "source", tmp_path / "target"
    src.mkdir()
    dst.mkdir()
    layout = getattr(ApplicationLayout, mode)(src, create=True)
    initialize_library(layout)
    return src, dst, layout


@pytest.mark.parametrize("mode,other", [("standard", "portable"), ("portable", "standard")])
def test_clone_exact_library_cover_history_and_recovery(tmp_path, qapp, mode, other):
    src, dst, layout = parents(tmp_path, mode)
    lib = LibraryDatabase(layout.library_database())
    gid = lib.create_game("Fixture", "PS2")
    vid = lib.list_versions(gid)[0]["id"]
    with open_session(layout) as session:
        store = ApplicationTitleStorage(layout, session=session, resume=True)
        store.create_session_baseline()
        editor = LibraryTitleEditor(store.database, store.backups, development_mode=True, storage_context=store)
        for color in ("red", "blue"):
            games = session.adapter.load()
            plan = session.cache.preview_assignment(games, vid, image_bytes(color), source_label="fixture.png")
            session.cache.assign(games, plan, confirmed=True, front_cover_confirmed=True, rights_confirmed=True)
        history = session.cache.history(vid)
        assert editor.rename_game(gid, "Renamed Fixture", confirmed=True).changed
        session.pipeline.enqueue(vid, {"fixture": True})
        (layout.directory("staging") / "unrelated.bin").write_bytes(b"not cloned")
        artwork_path = session.cache._path
    original = layout.library_database().read_bytes()
    original_art = artwork_path.read_bytes()
    receipt, _ = read_editor_receipt(layout)
    with stage_closed_library_clone(src, mode, dst, other, confirmed=True) as clone:
        assert not (dst / "GAM-data").exists()
        target = clone.publish()
    assert target.layout_id != layout.layout_id
    assert target.library_database().read_bytes() == original == layout.library_database().read_bytes()
    assert artwork_path.read_bytes() == original_art
    assert not target.queue_database().exists()
    assert not list(target.directory("staging").iterdir())
    rebound, _ = read_editor_receipt(target)
    assert rebound == dict(receipt, layout_id=target.layout_id)
    with ApplicationArtworkCache.open_layout(target) as cache:
        assert cache.history(vid) == history
    with open_session(target) as session:
        assert vid in session.cache.load(session.adapter.load()).images
        restored = ApplicationTitleStorage(target, session=session, resume=True)
        assert restored.checked_baseline().is_file()
        assert not session.pipeline.jobs()


def test_refusals_and_tampered_stage(tmp_path):
    src, dst, layout = parents(tmp_path)
    with pytest.raises(PermissionError):
        with stage_closed_library_clone(src, "standard", dst, "portable"):
            pass
    with package_use_lock(src, state=True), pytest.raises(RuntimeError, match="already running"):
        with stage_closed_library_clone(src, "standard", dst, "portable", confirmed=True):
            pass
    with stage_closed_library_clone(src, "standard", dst, "portable", confirmed=True) as clone:
        with clone.layout.library_database().open("ab") as stream:
            stream.write(b"changed")
        with pytest.raises(ValueError, match="content changed"):
            clone.publish()
    assert not (dst / "GAM-data").exists()
    existing = ApplicationLayout.portable(dst, create=True)
    with pytest.raises(FileExistsError):
        with stage_closed_library_clone(src, "standard", dst, "portable", confirmed=True):
            pass
    assert ApplicationLayout.portable(dst) == existing


def test_unknown_trigger_refused_before_copy(tmp_path):
    src, dst, layout = parents(tmp_path)
    with sqlite3.connect(layout.library_database()) as db:
        db.execute("CREATE TRIGGER unsafe_test AFTER INSERT ON games BEGIN SELECT 1; END")
    with pytest.raises(ValueError, match="trigger"):
        with stage_closed_library_clone(src, "standard", dst, "portable", confirmed=True):
            pass
    assert not (dst / "GAM-data").exists()

def test_install_clones_only_after_registration_and_never_overwrites(tmp_path):
    src, dst, layout = parents(tmp_path, "portable")
    lib = LibraryDatabase(layout.library_database())
    lib.create_game("Fixture", "PS2")
    package = tmp_path / "package"
    package.mkdir()
    install_target = tmp_path / "installed"
    called = []
    def install():
        assert not (dst / "GAM-data").exists()
        with pytest.raises(RuntimeError, match="already running"):
            with package_use_lock(src, state=True):
                pass
        called.append(True)
        install_target.mkdir()
    target = install_with_portable_clone(src, dst, package, install_target, install)
    assert called == [True]
    assert target.library_database().read_bytes() == layout.library_database().read_bytes()
    with pytest.raises(FileExistsError):
        install_with_portable_clone(src, dst, package, install_target, lambda: pytest.fail("must not install"))
    assert target.library_database().read_bytes() == layout.library_database().read_bytes()


def test_install_failure_leaves_source_and_staged_recovery(tmp_path):
    src, dst, layout = parents(tmp_path, "portable")
    before = layout.library_database().read_bytes()
    package = tmp_path / "package"
    package.mkdir()
    def fail():
        raise OSError("simulated registration failure")
    with pytest.raises(RuntimeError, match="staging retained"):
        install_with_portable_clone(src, dst, package, tmp_path / "installed", fail)
    assert not (dst / "GAM-data").exists()
    assert len(list(dst.glob(".gam-clone-*"))) == 1
    assert layout.library_database().read_bytes() == before

def test_clone_origin_blocks_conflicting_or_unrelated_pull(tmp_path):
    from game_archive_manager.core.library_sync_baseline import compare_for_pull, read_baselines
    src, dst, source = parents(tmp_path)
    with stage_closed_library_clone(src, "standard", dst, "portable", confirmed=True) as clone:
        target = clone.publish()
    assert read_baselines(source)["peers"] == {}
    assert set(read_baselines(target)["peers"]) == {source.layout_id}
    assert compare_for_pull(source,target)[0] == "same"
    LibraryDatabase(source.library_database()).create_game("Source change", "PS2")
    assert compare_for_pull(source,target)[0] == "fast-forward"
    assert compare_for_pull(target,source)[0] == "target-newer"
    LibraryDatabase(target.library_database()).create_game("Target change", "DS")
    assert compare_for_pull(source,target)[0] == "conflict"
    assert compare_for_pull(target,source)[0] == "conflict"
    unrelated = tmp_path/"unrelated"
    unrelated.mkdir()
    other = ApplicationLayout.portable(unrelated,create=True)
    initialize_library(other)
    assert compare_for_pull(source,other)[0] == "unrelated"

def test_standard_clone_receipt_recognized_by_data_removal(tmp_path):
    from game_archive_manager.core.standard_data_removal import _plan
    src, dst, source = parents(tmp_path,"portable")
    with stage_closed_library_clone(src,"portable",dst,"standard",confirmed=True) as clone:
        target=clone.publish()
    files, directories = _plan(target)
    assert "library/sync-baselines.json" in files
    assert source.library_database().exists()
