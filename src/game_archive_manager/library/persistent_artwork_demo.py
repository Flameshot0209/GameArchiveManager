"""Explicit synthetic-only durable artwork GUI demo.

Create:
    python -m game_archive_manager.library.persistent_artwork_demo create --fixture-root <existing-synthetic-directory>
Reopen (retain the exact path and ID printed by create):
    python -m game_archive_manager.library.persistent_artwork_demo reopen --store-path <path> --store-id <id>

No real library, source spreadsheet, archive, or normal startup is opened.
Only the explicitly chosen development sidecar and its safety backups persist.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys

from PySide6.QtWidgets import QApplication

from .artwork_review import PersistentArtworkReviewPanel
from .grid_preview import DEMO_GAMES
from .persistent_artwork_cache import ArtworkStore, PersistentArtworkCache

DEMO_NAMESPACE = "synthetic-artwork-review-demo-v1"


def create_demo_store(fixture_root):
    """Create an isolated store only on explicit request."""
    with PersistentArtworkCache.create(fixture_root, DEMO_NAMESPACE, development_mode=True) as cache:
        return cache.store


def open_demo_review(store):
    return PersistentArtworkReviewPanel(
        DEMO_GAMES, store=store, library_namespace=DEMO_NAMESPACE, development_mode=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Synthetic persistent artwork review; no real library.")
    actions = parser.add_subparsers(dest="action", required=True)
    create = actions.add_parser("create", help="Create a unique store in an existing synthetic fixture root")
    create.add_argument("--fixture-root", type=Path, required=True)
    reopen = actions.add_parser("reopen", help="Open the exact previously created demo store")
    reopen.add_argument("--store-path", type=Path, required=True)
    reopen.add_argument("--store-id", required=True)
    args = parser.parse_args(argv)
    app = QApplication([sys.argv[0]])
    if args.action == "create":
        store = create_demo_store(args.fixture_root)
    else:
        store = ArtworkStore(args.store_path, args.store_id, DEMO_NAMESPACE)
    print(f"Store path: {store.path}\nStore ID: {store.store_id}\nNamespace: {DEMO_NAMESPACE}", flush=True)
    panel = open_demo_review(store)
    app.aboutToQuit.connect(panel.close)
    panel.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
