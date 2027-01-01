"""Application-owned backend integration, with no real network or archive."""
import hashlib
import io
from pathlib import Path
import shutil
import time
import zipfile

import pytest
from PySide6.QtCore import QByteArray, QBuffer, QIODevice
from PySide6.QtGui import QImage, QColor

from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.library.acquisition_session import AcquisitionSession, AuthorizedRelease
from game_archive_manager.library.application_artwork_cache import ApplicationArtworkCache
from game_archive_manager.library.artwork_providers import ArtworkResolver, CoverCandidate
from game_archive_manager.library.authorized_transport import AccessRule
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.grid_adapter import LibraryGridAdapter
from game_archive_manager.library.persistent_pipeline import PersistentPipeline


def _png():
    image = QImage(16, 24, QImage.Format.Format_RGB32)
    image.fill(QColor("blue"))
    data = QByteArray()
    buffer = QBuffer(data)
    assert buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buffer, "PNG")
    return bytes(data)


def _zip():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("fixture.iso", b"synthetic game")
    return stream.getvalue()


class FixtureCovers:
    name = "Fixture"
    def candidates(self, query):
        return (CoverCandidate(self.name, query.title, query.platform, query.edition,
                               query.region, "https://fixture.invalid/cover.png"),)


class FixtureTransport:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []
    def open(self, url, *, max_bytes):
        self.calls.append(url)
        assert max_bytes >= len(self.payload)
        return io.BytesIO(self.payload)


def _wait(pipeline):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        jobs = pipeline.jobs()
        if jobs and all(job.state in ("complete", "failed") for job in jobs):
            return jobs
        time.sleep(.02)
    raise AssertionError("Workers did not reach a terminal state")


def test_complete_app_owned_pipeline_and_portable_reopen(tmp_path):
    launch = tmp_path / "old portable"
    launch.mkdir()
    dest = tmp_path / "authorized synthetic destination"
    dest.mkdir()
    layout = ApplicationLayout.portable(launch, create=True)
    library = LibraryDatabase(layout.library_database())
    library.initialize()
    digital = DigitalArchive(layout.library_database())
    digital.initialize()
    version = library.list_versions(library.create_game("Synthetic Adventure", "PS2"))[0]["id"]
    second = library.list_versions(library.create_game("Historical", "PS2"))[0]["id"]
    digital.mark_imported_verified(second)
    unresolved = library.list_versions(library.create_game("Unresolved", "PS2"))[0]["id"]
    payload = _zip()
    release = AuthorizedRelease(version, "Synthetic Adventure", "PS2", "",
                                "https://fixture.invalid/approved/fixture.zip",
                                hashlib.sha256(payload).hexdigest())
    data = _png()
    transport = FixtureTransport(payload)
    fetch_calls = []
    def fetch(url, *, max_bytes):
        fetch_calls.append(url)
        return data

    params = dict(destination=dest, releases=[release],
                  access_rules=[AccessRule("fixture.invalid", "/approved/", "Synthetic permission")],
                  artwork_resolver=ArtworkResolver([FixtureCovers()], fetch),
                  may_use_artwork=lambda candidate: True, max_download_bytes=4096,
                  max_extracted_bytes=4096, transport=transport)
    with AcquisitionSession(layout=layout, **params) as session:
        plan = session.prepare("PS2")
        assert {row.version.version_id for row, _ in plan} == {version, unresolved}
        queued, unavailable = session.queue_console("PS2")
        assert len(queued) == 1 and unavailable == (unresolved,)
        assert session.queue_console("PS2")[0][0].job_id == queued[0].job_id
        session.start()
        jobs = _wait(session.pipeline)
        assert jobs[0].state == "complete", jobs[0].error
        assert jobs[0].receipts["artwork"]["status"] == "assigned"
        assert len(session.cache.history(version)) == 1
        assert digital.get_record(version)["hash_matched"] is None
        assert Path(digital.get_record(version)["file_path"]).read_bytes() == b"synthetic game"
        assert len(digital.history(version)) == 1
        assert len(transport.calls) == len(fetch_calls) == 1

    copy = tmp_path / "new drive simulation"
    shutil.copytree(launch, copy)
    relocated = ApplicationLayout.portable(copy)
    assert relocated.layout_id == layout.layout_id
    assert relocated.library_database() != layout.library_database()
    with AcquisitionSession(layout=relocated, **params) as session:
        assert session.pipeline.jobs()[0].state == "complete"
        assert session.cache.history(version)[0].image_sha256 == jobs[0].receipts["artwork"]["image_sha256"]
        assert not session.queue_console("PS2")[0]
        assert len(transport.calls) == len(fetch_calls) == 1

    # Both the closed Portable application and its owned archive may move.
    # Only the copied database is rebound; the original remains untouched.
    moved_dest = tmp_path / "new archive drive simulation"
    shutil.copytree(dest, moved_dest)
    moved_params = {**params, "destination": moved_dest}
    old_path = digital.get_record(version)["file_path"]
    with AcquisitionSession(layout=relocated, **moved_params) as session:
        assert session.relocation_issues == []
        rebound = session.digital.get_record(version)
        assert Path(rebound["file_path"]).parent.parent == moved_dest
        assert Path(rebound["file_path"]).read_bytes() == b"synthetic game"
        assert len(session.digital.history(version)) == 2
        assert session.pipeline.jobs()[0].state == "complete"
        assert digital.get_record(version)["file_path"] == old_path
        assert len(digital.history(version)) == 1
        from game_archive_manager.library.destination_anchor import DestinationAnchor
        with pytest.raises(RuntimeError):
            DestinationAnchor(moved_dest, relocated.layout_id)
    with AcquisitionSession(layout=relocated, **moved_params) as session:
        assert len(session.digital.history(version)) == 2
        assert session.relocation_issues == []


def test_portable_state_does_not_adopt_unmarked_directory(tmp_path):
    (tmp_path / "GAM-data").mkdir()
    with pytest.raises(ValueError):
        ApplicationLayout.portable(tmp_path, create=True)


def test_portable_pending_ledger_reopens_at_new_path(tmp_path):
    old = tmp_path / "old"
    old.mkdir()
    layout = ApplicationLayout.portable(old, create=True)
    with PersistentPipeline(layout.queue_database()) as pipeline:
        job = pipeline.enqueue("generated-version", {"source": "synthetic"})
        pipeline._claim("download")
    new = tmp_path / "new"
    shutil.copytree(old, new)
    relocated = ApplicationLayout.portable(new)
    with PersistentPipeline(relocated.queue_database()) as pipeline:
        assert pipeline.jobs()[0].job_id == job.job_id
        assert pipeline.jobs()[0].state == "pending"
        assert pipeline.run_next("download", lambda _: {"verified": True})
        assert pipeline.jobs()[0].stage == "extract"
    with PersistentPipeline(layout.queue_database()) as pipeline:
        assert pipeline.jobs()[0].stage == "download"


def test_disallowed_artwork_does_not_fetch():
    def no_fetch(*args, **kwargs):
        pytest.fail("Disallowed artwork should not be retrieved")
    from game_archive_manager.library.artwork_providers import CoverQuery
    resolver = ArtworkResolver([FixtureCovers()], no_fetch)
    assert resolver.retrieve(CoverQuery("Synthetic", "PS2"),
                             allow_candidate=lambda _: False).status == "unavailable"


def test_application_workspace_updates_library_after_acquisition_tab_closes(tmp_path):
    from PySide6.QtWidgets import QApplication
    from game_archive_manager.app import MainWindow
    app = QApplication.instance() or QApplication([])
    launch = tmp_path / "app"
    launch.mkdir()
    dest = tmp_path / "owned"
    dest.mkdir()
    layout = ApplicationLayout.portable(launch, create=True)
    db = LibraryDatabase(layout.library_database())
    db.initialize()
    DigitalArchive(layout.library_database()).initialize()
    version = db.list_versions(db.create_game("Synthetic UI", "PS2"))[0]["id"]
    release = AuthorizedRelease(version, "Synthetic UI", "PS2", "",
                                "https://fixture.invalid/approved/fixture.zip", "")
    payload, cover = _zip(), _png()
    session = AcquisitionSession(layout=layout, destination=dest, releases=[release],
        access_rules=[AccessRule("fixture.invalid", "/approved/", "Synthetic permission")],
        artwork_resolver=ArtworkResolver([FixtureCovers()], lambda url, max_bytes: cover),
        may_use_artwork=lambda _: True, max_download_bytes=4096,
        max_extracted_bytes=4096, transport=FixtureTransport(payload))
    window = MainWindow(application_acquisition_session=session)
    panel = window.application_library_view.connected_panel
    window.show()
    try:
        assert panel.open_pending_acquisition()
        queue = panel.pending_panel
        assert queue.start.isEnabled()
        queue.start.click()
        # Closing the view must not cancel the session-owned workers.
        assert panel.workspace_tabs.close_page(queue)
        panel.workspace_tabs.setCurrentWidget(panel.workspace_tabs.primary)
        jobs = _wait(session.pipeline)
        assert jobs[0].state == "complete", jobs[0].error
        panel._poll_application_acquisition()
        app.processEvents()
        assert DigitalArchive(layout.library_database()).get_record(version)["origin"] == "application"
        assert queue.table.item(0, 2).text() == "Complete"
        assert queue.table.item(0, 4).text() == "Complete"
        assert panel.grid.tree.topLevelItemCount() == 1
        assert panel.open_artwork_review()
        assert panel._artwork_review_window is not None
        assert panel.open_pending_acquisition()
        assert panel.pending_panel is queue
    finally:
        session.stop_after_current()
        window.close()
        app.processEvents()

def test_authorized_catalog_matches_future_import_ids_not_ambiguous_titles(tmp_path):
    from game_archive_manager.application_startup import initialize_library
    # Use a new synthetic database and explicit permitted catalog without
    # knowing the future version UUID. No transfers occur during preparation.
    root=tmp_path / "portable"
    root.mkdir()
    destination=tmp_path / "games"
    destination.mkdir()
    layout=ApplicationLayout.portable(root, create=True)
    db=LibraryDatabase(initialize_library(layout))
    payload=_zip()
    catalog=AuthorizedRelease("", "Future Puzzle", "PS2", "",
                              "https://fixture.invalid/approved/fixture.zip",
                              hashlib.sha256(payload).hexdigest())
    transport=FixtureTransport(payload)
    with AcquisitionSession(layout=layout, destination=destination, releases=[catalog],
                            access_rules=[AccessRule("fixture.invalid", "/approved/", "Synthetic permission")],
                            artwork_resolver=ArtworkResolver([], lambda *a, **k: b""),
                            may_use_artwork=lambda _: False, max_download_bytes=4096,
                            max_extracted_bytes=4096, transport=transport) as session:
        assert session.prepare("PS2") == ()
        gid=db.create_game("Future Puzzle", "PS2")
        version=db.list_versions(gid)[0]["id"]
        prepared=session.prepare("PS2")
        assert len(prepared)==1 and prepared[0][1].version_id==version
        assert not transport.calls
        assert len(session.queue_console("PS2")[0])==1
        assert not transport.calls
        db.create_game("Future Puzzle", "PS2")
        assert all(release is None for _, release in session.prepare("PS2"))
        assert not transport.calls


def test_application_artwork_queue_independent_of_destination(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication([])
    from game_archive_manager.app import MainWindow
    from game_archive_manager.library.artwork_review import ApplicationArtworkReviewPanel
    launch = tmp_path / "portable artwork"
    launch.mkdir()
    layout = ApplicationLayout.portable(launch, create=True)
    library = LibraryDatabase(layout.library_database())
    library.initialize()
    DigitalArchive(layout.library_database()).initialize()
    from game_archive_manager.library.physical import PhysicalCollection
    PhysicalCollection(layout.library_database()).initialize()
    first = library.list_versions(library.create_game("Synthetic First", "PS2"))[0]["id"]
    cover = _png()
    calls = []
    def fetch(url, *, max_bytes):
        calls.append(url)
        return cover
    params = dict(destination=None, releases=(), access_rules=(),
                  artwork_resolver=ArtworkResolver([FixtureCovers()], fetch),
                  may_use_artwork=lambda candidate: True, max_download_bytes=1,
                  max_extracted_bytes=1, auto_artwork=True)
    with AcquisitionSession(layout=layout, **params) as session:
        window = MainWindow(application_acquisition_session=session)
        window.show()
        panel = window.application_library_view.connected_panel
        assert _wait(session.artwork_pipeline)[0].state == "complete"
        assert session.pipeline.jobs() == ()
        assert session.cache.history(first)
        assert panel.open_artwork_review()
        viewer = panel._artwork_review_window
        assert isinstance(viewer, ApplicationArtworkReviewPanel)
        assert "DEVELOPMENT" not in viewer.windowTitle()
        assert viewer.retrieve_all.isEnabled()
        from game_archive_manager.library.artwork_report import ArtworkReportDialog
        snapshots = []
        with monkeypatch.context() as patch:
            patch.setattr(ArtworkReportDialog, "exec", lambda dialog: snapshots.append(dialog.rows))
            patch.setattr(session.cache, "load", lambda *a: pytest.fail("report decoded cached artwork"))
            viewer.retrieval_report.click()
            assert snapshots[0][0].version_id == first
            assert snapshots[0][0].state == "Complete"
            assert viewer._queue([first]) == 0
        panel._poll_application_acquisition()  # establish baseline completion evidence
        second = library.list_versions(library.create_game("Synthetic Second", "PS2"))[0]["id"]
        loads = []
        original_load = session.cache.load
        def counted_load(records):
            records = list(records)
            loads.append(sum(len(r["versions"]) for r in records))
            return original_load(records)
        with monkeypatch.context() as patch:
            patch.setattr(session.cache,"load",counted_load)
            if viewer.cache is not session.cache:
                patch.setattr(viewer.cache,"load",lambda *a: pytest.fail("duplicate cover verification"))
            assert panel.refresh()
        assert loads == [2]
        assert len(_wait(session.artwork_pipeline)) == 2
        assert all(job.state == "complete" for job in session.artwork_pipeline.jobs())
        assert session.cache.history(second)
        # A completed background job must not load unrelated game covers or
        # replace any tree/tile identity in either visible workspace.
        roots = [panel.grid.tree.topLevelItem(i) for i in range(2)]
        tiles = [panel.grid.tiles.item(i) for i in range(2)]
        review_roots = [viewer.grid.tree.topLevelItem(i) for i in range(2)]
        load_records, load_images = session.adapter.load, session.cache.load
        calls_to_load, decoded_versions = [], []
        def scoped_records(**kwargs):
            assert kwargs == {"version_id": second}
            calls_to_load.append(kwargs)
            return load_records(**kwargs)
        def scoped_images(records):
            records = list(records)
            decoded_versions.extend(v["id"] for r in records for v in r["versions"])
            assert decoded_versions == [second]
            return load_images(records)
        with monkeypatch.context() as patch:
            patch.setattr(session.adapter, "load", scoped_records)
            patch.setattr(session.cache, "load", scoped_images)
            panel._poll_application_acquisition()
        assert calls_to_load == [{"version_id": second}]
        assert decoded_versions == [second]
        assert all(panel.grid._front_covers.has_cover(v) for v in (first, second))
        assert all(viewer.grid._front_covers.has_cover(v) for v in (first, second))
        assert all(panel.grid.tree.topLevelItem(i) is root for i, root in enumerate(roots))
        assert all(panel.grid.tiles.item(i) is tile for i, tile in enumerate(tiles))
        assert all(viewer.grid.tree.topLevelItem(i) is root for i, root in enumerate(review_roots))
        assert session.queue_artwork([first, second], retry_failed=True) == 0
        assert len(calls) == 2
        assert window.close()
        app.processEvents()
    with AcquisitionSession(layout=layout, **params) as session:
        assert len(session.artwork_pipeline.jobs()) == 2
        assert session.queue_artwork([first, second]) == 0
        assert session.cache.history(first)
        assert len(calls) == 2


def test_artwork_only_ledger_recovery_and_retry(tmp_path):
    path = tmp_path / "artwork.sqlite3"
    with PersistentPipeline(path, artwork_only=True) as ledger:
        with pytest.raises(ValueError):
            ledger.enqueue("not-a-download", {"url":"example"})
        assert ledger.enqueue_artwork(["one","one","two"]) == 2
        assert ledger.enqueue_artwork(["one","two"]) == 0
        def fail(job):
            raise ValueError("no exact match")
        assert ledger.run_next("artwork", fail)
        assert ledger.enqueue_artwork(["one"]) == 0
        assert ledger.jobs()[0].state == "failed"
        assert ledger.enqueue_artwork(["one"], retry_failed=True) == 1
        claimed = ledger._claim("artwork")
        assert claimed[0].version_id == "one"
    with PersistentPipeline(path, artwork_only=True) as ledger:
        assert [job.state for job in ledger.jobs()] == ["pending","pending"]
        assert ledger.run_next("artwork", lambda job: {"status":"assigned"})
        assert ledger.jobs()[0].state == "complete"
        assert ledger.enqueue_artwork(["one"], retry_failed=True) == 0


def test_artwork_pacing_cooldown_and_permission(tmp_path):
    from urllib.error import HTTPError
    from game_archive_manager.library.artwork_transport import ArtworkTransport, ArtworkDeferred
    clock = [100.0]
    calls = []
    class Transport:
        rules = (AccessRule("example.invalid", "/art/", "synthetic permission"),)
        def fetch(self, url, *, max_bytes):
            calls.append((url, clock[0]))
            if url.endswith("limited"):
                raise HTTPError(url, 429, "limited", {"Retry-After":"900"}, None)
            return b"ok"
    transport = ArtworkTransport(Transport(), clock=lambda:clock[0],
                                 wait=lambda delay:clock.__setitem__(0,clock[0]+delay))
    url = "https://example.invalid/art/"
    assert transport.fetch(url+"a", max_bytes=2) == b"ok"
    assert transport.fetch(url+"b", max_bytes=2) == b"ok"
    assert calls[1][1]-calls[0][1] >= 1
    with pytest.raises(ArtworkDeferred) as error:
        transport.fetch(url+"limited", max_bytes=2)
    assert error.value.seconds >= 900
    with pytest.raises(ArtworkDeferred):
        transport.fetch(url+"b", max_bytes=2)
    with pytest.raises(ValueError):
        transport.fetch("https://other.invalid/art/a", max_bytes=2)
    assert len(calls) == 3
    with PersistentPipeline(tmp_path/"art.sqlite3", artwork_only=True) as queue:
        queue.enqueue_artwork(["one","two"])
        def deferred(_):
            raise ArtworkDeferred(60)
        assert queue.run_next("artwork", deferred)
        assert all(job.state == "pending" for job in queue.jobs())
        assert not queue.run_next("artwork", deferred)
        assert sum(job.attempts for job in queue.jobs()) == 1

def test_acquisition_receipt_refresh_keeps_unrelated_widgets_and_skips_full_grid_reads(tmp_path,monkeypatch):
    from PySide6.QtWidgets import QApplication
    from game_archive_manager.app import MainWindow
    app=QApplication.instance() or QApplication([])
    root=tmp_path/"portable";root.mkdir()
    dest=tmp_path/"owned";dest.mkdir()
    layout=ApplicationLayout.portable(root,create=True);lib=LibraryDatabase(layout.library_database())
    lib.initialize();DigitalArchive(layout.library_database()).initialize()
    vid=lib.list_versions(lib.create_game("A Acquired","PS2"))[0]["id"]
    other=lib.list_versions(lib.create_game("B Unrelated","PS3"))[0]["id"]
    release=AuthorizedRelease(vid,"A Acquired","PS2","","https://fixture.invalid/approved/fixture.zip","")
    with AcquisitionSession(layout=layout,destination=dest,releases=[release],
            access_rules=[AccessRule("fixture.invalid","/approved/","Synthetic permission")],
            artwork_resolver=ArtworkResolver([FixtureCovers()],lambda url,max_bytes:_png()),
            may_use_artwork=lambda _:True,max_download_bytes=4096,max_extracted_bytes=4096,
            transport=FixtureTransport(_zip()),auto_artwork=False) as session:
        window=MainWindow(application_acquisition_session=session)
        panel=window.application_library_view.connected_panel
        window.show()
        try:
            assert panel.open_pending_acquisition()
            queue=panel.pending_panel
            queue.console.setCurrentText("PS3")
            assert panel.open_artwork_review()
            viewer=panel._artwork_review_window
            panel._poll_application_acquisition()
            unrelated=panel.grid.tree.topLevelItem(1)
            unrelated_tile=panel.grid.tiles.item(1)
            unrelated_art=viewer.grid.tree.topLevelItem(1)
            pending_cell=queue.table.item(0,0)
            session.queue_console("PS2")
            panel._poll_application_acquisition()
            session.pipeline.run_next("download",session._download)
            load=session.adapter.load;cache=session.cache.load
            calls=[]
            def scoped(**kw):
                assert kw=={"version_id":vid}
                calls.append(kw)
                return load(**kw)
            def scoped_cache(records):
                records=list(records)
                assert [v["id"] for g in records for v in g["versions"]]==[vid]
                return cache(records)
            def no_replan(*a,**k):
                raise AssertionError("Unrelated console acquisition plan was rebuilt")
            with monkeypatch.context() as patch:
                patch.setattr(session.adapter,"load",scoped)
                patch.setattr(session.cache,"load",scoped_cache)
                patch.setattr(session,"prepare",no_replan)
                panel._poll_application_acquisition()
            session.pipeline.run_next("extract",session._extract)
            with monkeypatch.context() as patch:
                patch.setattr(session.adapter,"load",scoped)
                patch.setattr(session.cache,"load",scoped_cache)
                patch.setattr(session,"prepare",no_replan)
                panel._poll_application_acquisition()
            session.pipeline.run_next("artwork",session._retrieve_artwork)
            with monkeypatch.context() as patch:
                patch.setattr(session.adapter,"load",scoped)
                patch.setattr(session.cache,"load",scoped_cache)
                patch.setattr(session,"prepare",no_replan)
                panel._poll_application_acquisition()
            assert len(calls)>=2
            assert panel.grid.tree.topLevelItem(1) is unrelated
            assert panel.grid.tiles.item(1) is unrelated_tile
            assert viewer.grid.tree.topLevelItem(1) is unrelated_art
            assert queue.table.item(0,0) is pending_cell
            assert panel.grid.tree.topLevelItem(0).child(0).text(2)=="Verified"
            assert panel.grid._front_covers.has_cover(vid)
            assert not panel.grid._front_covers.has_cover(other)
            queue.console.setCurrentText("PS2")
            assert queue.table.item(0,2).text()=="Complete"
        finally:
            window.close();app.processEvents()


def test_application_retries_missing_artwork_once_per_revision(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication
    from game_archive_manager.app import MainWindow
    from game_archive_manager.application_startup import initialize_library
    from game_archive_manager.library import artwork_retry_policy as policy
    from game_archive_manager.library.artwork_removal_recovery import CANCELLATION
    app = QApplication.instance() or QApplication([])
    launch = tmp_path / "portable"
    launch.mkdir()
    layout = ApplicationLayout.portable(launch, create=True)
    initialize_library(layout)
    library = LibraryDatabase(layout.library_database())
    first = library.list_versions(library.create_game("Initially missing", "PS2"))[0]["id"]
    cancelled = library.list_versions(library.create_game("Cancelled fixture", "PS2"))[0]["id"]
    queries = []
    class Provider(FixtureCovers):
        available = False
        def candidates(self, query):
            queries.append(query.title)
            return super().candidates(query) if self.available else ()
    provider = Provider()
    params = dict(destination=None,releases=(),access_rules=(),
                  artwork_resolver=ArtworkResolver([provider],lambda url,**kw: _png()),
                  may_use_artwork=lambda candidate: True,max_download_bytes=1,
                  max_extracted_bytes=1,auto_artwork=True)
    def open_window(session):
        w = MainWindow(application_acquisition_session=session)
        w.show()
        return w
    with AcquisitionSession(layout=layout, **params) as session:
        session.artwork_pipeline.enqueue_artwork([cancelled])
        # Seed the exact terminal receipt normally emitted by removal recovery.
        with session.artwork_pipeline._transaction() as db:
            db.execute("UPDATE pipeline_jobs SET state='failed',error=? WHERE version_id=?",
                       (CANCELLATION,cancelled))
        window = open_window(session)
        assert all(j.state == "failed" for j in _wait(session.artwork_pipeline))
        assert queries == ["Initially missing"]
        assert window.close()
        app.processEvents()
    with AcquisitionSession(layout=layout, **params) as session:
        window = open_window(session)
        assert session.artwork_pipeline.jobs()[1].attempts == 1
        assert window.application_library_view.connected_panel.refresh()
        assert queries == ["Initially missing"]
        assert window.close()
        app.processEvents()
    monkeypatch.setattr(policy,"POLICY_REVISION","next-test-policy")
    provider.available = True
    with AcquisitionSession(layout=layout, **params) as session:
        window = open_window(session)
        jobs = {j.version_id:j for j in _wait(session.artwork_pipeline)}
        assert jobs[first].state == "complete" and jobs[first].attempts == 2
        assert jobs[cancelled].state == "failed" and jobs[cancelled].error == CANCELLATION
        assert session.cache.history(first)
        assert queries == ["Initially missing","Initially missing"]
        assert window.close()
        app.processEvents()
    with AcquisitionSession(layout=layout, **params) as session:
        window = open_window(session)
        assert queries == ["Initially missing","Initially missing"]
        assert session.artwork_pipeline.jobs()[1].attempts == 2
        assert window.close()
        app.processEvents()


def test_artwork_retry_marker_recovery_and_unknown_state(tmp_path, monkeypatch):
    from game_archive_manager.library import artwork_retry_policy as policy
    launch = tmp_path / "portable"
    launch.mkdir()
    layout = ApplicationLayout.portable(launch, create=True)
    assert policy.needs_retry(layout)
    policy.mark_retried(layout)
    marker = layout.directory("queues") / policy.MARKER
    pending = layout.directory("queues") / policy.PENDING
    marker.replace(pending)
    assert not policy.needs_retry(layout)
    assert marker.exists() and not pending.exists()
    monkeypatch.setattr(policy,"POLICY_REVISION","new-test-policy")
    assert policy.needs_retry(layout)
    pending.write_bytes(b"unknown evidence")
    with pytest.raises(ValueError):
        policy.needs_retry(layout)
    assert pending.read_bytes() == b"unknown evidence"


@pytest.mark.parametrize("direct_binding",[False,True])
def test_completed_independent_acquisition_catalog_removal_and_restoration(tmp_path,direct_binding):
    from game_archive_manager.application_startup import initialize_library
    from game_archive_manager.library.application_title_storage import ApplicationTitleStorage
    from game_archive_manager.library.record_deletion import preview_record_deletion,execute_record_deletion
    from game_archive_manager.library.record_restoration import preview_record_restoration,execute_record_restoration
    from game_archive_manager.library.retained_acquisition_history import digest,retired_job_ids
    import sqlite3
    launch=tmp_path/"portable"
    dest=tmp_path/"archive"
    launch.mkdir();dest.mkdir()
    layout=ApplicationLayout.portable(launch,create=True)
    path=initialize_library(layout)
    library=LibraryDatabase(path)
    gid=library.create_game("Acquired fixture","PS2")
    vid=library.list_versions(gid)[0]["id"]
    payload=_zip()
    transport=FixtureTransport(payload)
    release=AuthorizedRelease(vid if direct_binding else "","Acquired fixture","PS2","",
                              "https://fixture.invalid/approved/fixture.zip",hashlib.sha256(payload).hexdigest())
    cover=_png()
    params=dict(destination=dest,releases=[release],
        access_rules=[AccessRule("fixture.invalid","/approved/","Synthetic permission")],
        artwork_resolver=ArtworkResolver([FixtureCovers()],lambda *a,**kw:cover),
        may_use_artwork=lambda c:True,max_download_bytes=4096,max_extracted_bytes=4096,transport=transport)
    with AcquisitionSession(layout=layout,**params) as session:
        session.queue_console("PS2")
        session.start()
        job=_wait(session.pipeline)[0]
        assert job.state=="complete",job.error
        from dataclasses import replace
        from copy import deepcopy
        with pytest.raises(ValueError,match="queued or artwork-linked"):
            digest(replace(job,request={**job.request,"package":{"members":[]}}))
        with pytest.raises(ValueError,match="queued or artwork-linked"):
            digest(replace(job,state="failed"))
        damaged=deepcopy(job.receipts)
        damaged["extract"]["extraction"]["evidence"]["size"]+=1
        with pytest.raises(ValueError,match="receipts disagree"):
            digest(replace(job,receipts=damaged))
        session.stop_after_current()
        record=session.digital.get_record(vid)
        archive=Path(record["file_path"])
        evidence={p.relative_to(dest):p.read_bytes() for p in (dest/job.job_id).rglob("*") if p.is_file()}
        storage=ApplicationTitleStorage(layout,session=session,resume=True)
        storage.create_session_baseline()
        plan=preview_record_deletion(path,gid,application_policy=True,archive_policy=True)
        assert plan.eligible_for_further_review,plan.as_text()
        result=execute_record_deletion(path,storage.backups,plan,confirmed=True,
                                       development_mode=True,storage_context=storage)
        assert session.pipeline.jobs()==(job,)
        assert session.digital.get_record(vid) is None
        assert retired_job_ids(path,[job])=={job.job_id}
        assert archive.read_bytes()==b"synthetic game"
        assert not session.queue_console("PS2")[0]
        assert len(transport.calls)==1
        with sqlite3.connect(path) as db:
            import json
            raw=db.execute("SELECT before_json FROM gam_editor_audit WHERE id=?",(result.audit_id,)).fetchone()[0]
            assert json.loads(raw)["retained_acquisition_history"]=={vid:digest(job)}
    with AcquisitionSession(layout=layout,**params) as session:
        assert session.relocation_issues==[]
        assert session.pipeline.jobs()==(job,)
        storage=ApplicationTitleStorage(layout,session=session,resume=True)
        restore=preview_record_restoration(path,Path(result.backup_path),result.audit_id)
        with session.pipeline._transaction() as db:
            db.execute("UPDATE pipeline_jobs SET attempts=attempts+1 WHERE job_id=?",(job.job_id,))
        assert retired_job_ids(path,session.pipeline.jobs())==set()
        before=path.read_bytes()
        with pytest.raises(ValueError,match="Retained acquisition history differs"):
            execute_record_restoration(path,storage.backups,restore,confirmed=True,
                                       development_mode=True,storage_context=storage)
        assert path.read_bytes()==before
        with session.pipeline._transaction() as db:
            db.execute("UPDATE pipeline_jobs SET attempts=? WHERE job_id=?",(job.attempts,job.job_id))
        execute_record_restoration(path,storage.backups,restore,confirmed=True,
                                   development_mode=True,storage_context=storage)
        assert session.digital.get_record(vid)==record
        assert session.pipeline.jobs()==(job,)
        assert retired_job_ids(path,[job])==set()
        assert session.cache.history(vid)
        assert {p.relative_to(dest):p.read_bytes() for p in (dest/job.job_id).rglob("*") if p.is_file()}==evidence
        assert len(transport.calls)==1
    with AcquisitionSession(layout=layout,**params) as session:
        assert session.relocation_issues==[]
        assert session.pipeline.jobs()==(job,)

def test_close_active_artwork_cancel_then_finish_and_resume(tmp_path, qtbot, monkeypatch):
    from threading import Event
    from PySide6.QtWidgets import QMessageBox
    from game_archive_manager.app import MainWindow
    from game_archive_manager import application_startup
    root = tmp_path / "portable"; root.mkdir()
    layout = ApplicationLayout.portable(root, create=True)
    application_startup.initialize_library(layout)
    library = LibraryDatabase(layout.library_database())
    for title in ("First", "Second"):
        library.create_game(title, "PS2")
    entered, release = Event(), Event()
    calls = []
    class Provider(FixtureCovers):
        def candidates(self, query):
            calls.append(query.title)
            entered.set()
            assert release.wait(5)
            return super().candidates(query)
    params = dict(destination=None, releases=(), access_rules=(),
        artwork_resolver=ArtworkResolver([Provider()], lambda url, **kw: _png()),
        may_use_artwork=lambda _: True, max_download_bytes=4096, max_extracted_bytes=4096,
        auto_artwork=True)
    monkeypatch.setattr(application_startup, "read_application_profile", lambda _: dict(params))
    with application_startup.open_session(layout, automatic_artwork=True) as session:
        window = MainWindow(application_acquisition_session=session)
        window.show()
        try:
            qtbot.waitUntil(entered.is_set, timeout=4000)
            monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Cancel)
            assert not window.close()
            assert not session.shutdown_requested
            assert window.isVisible()
            monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)
            assert not window.close()
            assert session.shutdown_requested
            assert window.isVisible()
            release.set()
            qtbot.waitUntil(lambda: not window.isVisible(), timeout=5000)
        finally:
            release.set()
            if window.isVisible():
                window.close()
    assert len(calls) == 1
    with AcquisitionSession(layout=layout, **params) as session:
        assert sorted(j.state for j in session.artwork_pipeline.jobs()) == ["complete", "pending"]
        session.artwork_pipeline.set_stage_paused("artwork", True)
    with application_startup.open_session(layout, automatic_artwork=True) as session:
        assert session.artwork_pipeline.paused_stages() == ()
        window = MainWindow(application_acquisition_session=session)
        window.show()
        try:
            qtbot.waitUntil(lambda: all(j.state == "complete" for j in session.artwork_pipeline.jobs()), timeout=5000)
            assert len(calls) == 2
        finally:
            window.close()
