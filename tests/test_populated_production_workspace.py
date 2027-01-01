"""Production UI regression with a populated catalog and an active artwork worker."""
from contextlib import closing
from threading import Event
from time import monotonic

from PySide6.QtWidgets import QMessageBox, QInputDialog

from game_archive_manager.app import MainWindow
from game_archive_manager.application_startup import initialize_library
from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.library.acquisition_session import AcquisitionSession
from game_archive_manager.library.artwork_providers import ArtworkResolver
from game_archive_manager.library.database import LibraryDatabase
from test_application_acquisition_session import FixtureCovers, _png


def test_populated_production_workspace_responds_during_artwork(tmp_path, qtbot, monkeypatch):
    root = tmp_path / "portable"
    root.mkdir()
    layout = ApplicationLayout.portable(root, create=True)
    initialize_library(layout)
    db = LibraryDatabase(layout.library_database())
    # Bulk-load synthetic inputs, not the owner's library.
    with closing(db._connect()) as conn, conn:
        conn.executemany("INSERT INTO games(id,title) VALUES (?,?)",
                         [(f"g{i:04}", f"Synthetic Game {i:04}") for i in range(1425)])
        conn.executemany("INSERT INTO game_versions(id,game_id,platform,is_preferred) VALUES (?,?,?,1)",
                         [(f"v{i:04}", f"g{i:04}", "PS2" if i % 2 else "GBA") for i in range(1425)])
    alternate = db.add_version("g0000", "PS3")
    entered, release = Event(), Event()
    png = _png()

    class HeldProvider(FixtureCovers):
        def candidates(self, query):
            entered.set()
            if not release.wait(90):
                raise RuntimeError("Fixture release timed out")
            return super().candidates(query)

    warnings = []
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: warnings.append(a[2]) or QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QInputDialog, "getText", lambda *a, **k: ("Synthetic Game 0000 Renamed", True))
    with AcquisitionSession(layout=layout, destination=None, releases=(), access_rules=(),
            artwork_resolver=ArtworkResolver([HeldProvider()], lambda *a, **kw: png),
            may_use_artwork=lambda _: True, max_download_bytes=4096,
            max_extracted_bytes=4096, auto_artwork=False) as session:
        # Small but nonempty admitted cover cache: all changes use real validation.
        for i in range(32):
            games = session.adapter.load(version_id=f"v{i:04}")
            plan = session.cache.preview_assignment(games, f"v{i:04}", png, source_label="fixture.png")
            session.cache.assign(games, plan, confirmed=True, front_cover_confirmed=True, rights_confirmed=True)
        window = MainWindow(application_acquisition_session=session)
        panel = window.application_library_view.connected_panel
        window.show()
        try:
            assert panel.grid.tree.topLevelItemCount() == 1425
            assert panel.open_title_review()
            assert panel.open_saved_collections()
            editor = panel._title_review_window
            assert session.queue_artwork(["v1424"])
            qtbot.waitUntil(entered.is_set, timeout=10000)
            unaffected = panel.grid.tree.topLevelItem(500)
            unaffected_editor = editor.tree.topLevelItem(500)

            def reject_full(*a, **k):
                raise AssertionError("Unexpected full library refresh")
            times = {}
            def measure(label, action):
                begin = monotonic()
                assert action(), (label, warnings)
                times[label] = round(monotonic() - begin, 3)

            with monkeypatch.context() as patch:
                patch.setattr(panel, "refresh", reject_full)
                patch.setattr(editor, "refresh", reject_full)
                # Opening must reuse cache already admitted at startup.
                from game_archive_manager.library.grid_theme import ColorPillDelegate
                actual_size_hint = ColorPillDelegate.sizeHint
                size_calls = []
                def count_size(widget, option, index):
                    size_calls.append(1)
                    return actual_size_hint(widget, option, index)
                with monkeypatch.context() as opening:
                    opening.setattr(session.cache, "load", reject_full)
                    opening.setattr(ColorPillDelegate, "sizeHint", count_size)
                    measure("artwork_open_s", panel.open_artwork_review)
                assert len(size_calls) < 16000, len(size_calls)
                print("Artwork chip sizing calls:", len(size_calls))
                artwork = panel._artwork_review_window
                # Clicking the same workspace must focus its existing instance.
                measure("artwork_reopen_s", panel.open_artwork_review)
                assert panel._artwork_review_window is artwork
                measure("rename_s", lambda: panel.manual_controls.rename_game("g0000"))
                measure("preferred_s", lambda: panel.manual_controls.run(
                    "set_preferred", game_id="g0000", version_id=alternate))
                assert panel.grid.tree.topLevelItem(500) is unaffected
                assert editor.tree.topLevelItem(500) is unaffected_editor
                assert panel.grid.tree.topLevelItem(0).text(0) == "Synthetic Game 0000 Renamed"
                assert not warnings, warnings
                assert not release.is_set()
                release.set()
                qtbot.waitUntil(lambda: panel.grid._front_covers.has_cover("v1424"), timeout=20000)
                assert artwork.grid._front_covers.has_cover("v1424")
                assert session.artwork_pipeline.jobs()[0].state == "complete"
                print("populated-ui timing:", times)
        finally:
            release.set()
            session.artwork_pipeline.request_stop()
            qtbot.waitUntil(lambda: session.artwork_pipeline.worker_state() == "stopped", timeout=20000)
            window.close()
