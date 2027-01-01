"""Production artwork retention, regression and recovery on isolated libraries."""
from contextlib import closing
from pathlib import Path
import shutil
import sqlite3

import pytest

from game_archive_manager.application_startup import initialize_library, open_session
from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.library.application_artwork_cache import ApplicationArtworkCache
from game_archive_manager.library.artwork_backup_retention import BACKUP_INTERVAL, projection, retire_redundant_backups
from game_archive_manager.library.database import LibraryDatabase
from test_local_artwork_cache import qapp, image_bytes


def setup(tmp_path):
    root=tmp_path/"portable"
    root.mkdir()
    layout=ApplicationLayout.portable(root,create=True)
    initialize_library(layout)
    lib=LibraryDatabase(layout.library_database())
    gid=lib.create_game("Fixture","GBA")
    return layout, lib.list_versions(gid)[0]["id"]


def assign(session,vid,index):
    games=session.adapter.load()
    plan=session.cache.preview_assignment(games,vid,image_bytes("red" if index%2 else "blue"),
                                         source_label=f"fixture-{index}.png")
    return session.cache.assign(games,plan,confirmed=True,front_cover_confirmed=True,rights_confirmed=True)


def backups(path):
    return list(path.parent.glob("pre_assignment.*.sqlite3"))


def test_periodic_backup_is_bounded_and_reopens(tmp_path,qapp):
    layout,vid=setup(tmp_path)
    with open_session(layout) as session:
        cache=session.cache
        for i in range(BACKUP_INTERVAL*2+5):
            assert assign(session,vid,i).revision==i+1
            assert len(backups(cache._path))==1
        assert cache._checkpoint_count==BACKUP_INTERVAL*2
        chosen=cache.last_backup_path
        assert chosen.is_file()
        with closing(sqlite3.connect(chosen)) as db:
            assert db.execute("SELECT COUNT(*) FROM assignments").fetchone()==(BACKUP_INTERVAL*2,)
    with open_session(layout) as session:
        assert assign(session,vid,100).revision==BACKUP_INTERVAL*2+6
        assert session.cache.last_backup_path==chosen
        assert len(backups(session.cache._path))==1
    relocated=tmp_path/"relocated"
    layout.root.parent.rename(relocated)
    with open_session(ApplicationLayout.portable(relocated)) as session:
        assert assign(session,vid,101).revision==BACKUP_INTERVAL*2+7
        assert len(backups(session.cache._path))==1


def test_pruning_preserves_unknown_and_divergent_evidence(tmp_path,qapp):
    layout,vid=setup(tmp_path)
    with open_session(layout) as session:
        cache=session.cache
        assign(session,vid,1)
        redundant=cache._path.parent/"pre_assignment.redundant.sqlite3"
        shutil.copyfile(cache._path,redundant)
        assign(session,vid,2)
        newest=cache._path.parent/"pre_assignment.newest.sqlite3"
        shutil.copyfile(cache._path,newest)
        unknown=cache._path.parent/"pre_assignment.unknown.sqlite3"
        unknown.write_bytes(b"retain unknown evidence")
        divergent=cache._path.parent/"pre_assignment.divergent.sqlite3"
        shutil.copyfile(newest,divergent)
        with closing(sqlite3.connect(divergent)) as db, db:
            db.execute("UPDATE assignments SET source_label='Other evidence' WHERE revision=1")
        with closing(cache._connect(write=True)) as db:
            db.execute("BEGIN IMMEDIATE")
            before=projection(db)
            latest,n,_,retained=retire_redundant_backups(cache._path,db)
            assert projection(db)==before
            db.rollback()
        assert latest==(newest,2) and n==2
        assert unknown in retained and divergent in retained
        assert newest.exists() and unknown.exists() and divergent.exists() and not redundant.exists()
        assert len(cache.history(vid))==2


def test_failed_write_rolls_back_and_keeps_recovery(tmp_path,qapp,monkeypatch):
    layout,vid=setup(tmp_path)
    with open_session(layout) as session:
        cache=session.cache
        assign(session,vid,1)
        before=cache.history(vid)
        backup=cache.last_backup_path
        def fail(*args):
            raise RuntimeError("injected after insert")
        with monkeypatch.context() as patch:
            patch.setattr(cache,"_after_assignment",fail)
            with pytest.raises(RuntimeError,match="injected"):
                assign(session,vid,2)
        assert cache.history(vid)==before and backup.is_file()
        assert assign(session,vid,2).revision==2


def test_changed_checkpoint_is_retained_and_replaced(tmp_path,qapp):
    layout,vid=setup(tmp_path)
    with open_session(layout) as session:
        cache=session.cache
        assign(session,vid,1)
        old=cache.last_backup_path
        old.write_bytes(b"unexpected corrupted backup")
        assert assign(session,vid,2).revision==2
        assert old.read_bytes()==b"unexpected corrupted backup"
        assert cache.last_backup_path!=old
        with closing(sqlite3.connect(cache.last_backup_path)) as db:
            assert db.execute("SELECT COUNT(*) FROM assignments").fetchone()==(1,)
