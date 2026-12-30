"""Explicit synthetic native Windows archive review demo.

Create: python -m game_archive_manager.library.archive_review_demo create --fixture-root <existing-directory>
Reopen: python -m game_archive_manager.library.archive_review_demo reopen --store-path <printed-path> --store-id <printed-id>

Create makes a unique fixture directory containing only generated placeholder
files, a synthetic library and a development association sidecar. No real
game data or normal startup is involved.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys
from tempfile import mkdtemp

from PySide6.QtWidgets import QApplication

from .archive_inventory import InventoryScope
from .archive_review_panel import ArchiveReviewPanel
from .database import LibraryDatabase
from .drive_identity import VolumeObservation, VolumeSnapshot, reconcile_volumes
from .persistent_archive_associations import AssociationStore, PersistentArchiveAssociations, _file_identity
from .persistent_drive_registry import _ordinary_path
from .windows_archive_inventory import _NativeInventoryApi

DEMO_NAMESPACE = "synthetic-archive-review-demo-v1"
_PREFIX = "gam-archive-review-demo-"


def create_demo_store(fixture_root):
    if sys.platform != "win32":
        raise RuntimeError("Native fixture demo requires Windows.")
    root = _ordinary_path(Path(fixture_root))
    if not root.is_dir():
        raise ValueError("Choose an existing fixture parent directory.")
    fixture = Path(mkdtemp(prefix=_PREFIX, dir=root)).resolve(strict=True)
    library = fixture / "SyntheticLibrary.sqlite3"
    folder = fixture / "SyntheticArchives"
    folder.mkdir()
    for name in ("Example Adventure.iso", "Example Racing.iso", "Unknown Fixture.iso"):
        (folder / name).write_bytes(b"Generated synthetic placeholder only: " + name.encode("ascii"))
    db = LibraryDatabase(library)
    db.initialize()
    db.create_game("Example Adventure", "PS2")
    gid = db.create_game("Example Racing", "PS2")
    db.add_version(gid, "PS2", "Deluxe")
    db.create_game("Example Mystery", "PS2")
    service = PersistentArchiveAssociations.create(fixture, library, DEMO_NAMESPACE, development_mode=True)
    try:
        return service.store
    finally:
        service.close()


def reopen_demo_store(path, store_id):
    path = _ordinary_path(Path(path))
    fixture = path.parent.parent
    if not fixture.name.startswith(_PREFIX):
        raise ValueError("Exact synthetic demo fixture path required.")
    library = fixture / "SyntheticLibrary.sqlite3"
    store = AssociationStore(path, store_id, DEMO_NAMESPACE, fixture, library, _file_identity(library))
    service = PersistentArchiveAssociations.open(store, DEMO_NAMESPACE, development_mode=True)
    service.close()
    return store


def open_demo_panel(store):
    # Validate the exact handle before obtaining root metadata. Never enumerate
    # general volumes or choose an arbitrary archive directory.
    service = PersistentArchiveAssociations.open(store, DEMO_NAMESPACE, development_mode=True)
    service.close()
    if not store.fixture_root.name.startswith(_PREFIX):
        raise ValueError("Exact synthetic demo fixture required.")
    directory = _ordinary_path(store.fixture_root / "SyntheticArchives")
    if not directory.is_dir():
        raise ValueError("Synthetic archive directory missing.")
    api = _NativeInventoryApi()
    previous = api.begin()
    try:
        root = str(directory)[:3].upper()
        volume = api.root_volume_id(root)
    finally:
        api.end(previous)
    view = reconcile_volumes((), VolumeSnapshot((VolumeObservation(volume, (root,)),), True))
    scope = InventoryScope(str(directory), volume, (".iso",), max_entries=128, max_candidates=64)
    return ArchiveReviewPanel(store=store, namespace=DEMO_NAMESPACE, view=view, scope=scope,
                              platform="PS2", development_mode=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Synthetic Windows archive review demo")
    actions = parser.add_subparsers(dest="action", required=True)
    create = actions.add_parser("create")
    create.add_argument("--fixture-root", type=Path, required=True)
    reopen = actions.add_parser("reopen")
    reopen.add_argument("--store-path", type=Path, required=True)
    reopen.add_argument("--store-id", required=True)
    args = parser.parse_args(argv)
    app = QApplication([sys.argv[0]])
    store = (create_demo_store(args.fixture_root) if args.action == "create"
             else reopen_demo_store(args.store_path, args.store_id))
    print(f"Store path: {store.path}\nStore ID: {store.store_id}\nNamespace: {store.scope}", flush=True)
    panel = open_demo_panel(store)
    panel.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
