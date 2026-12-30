"""Application-owned advanced editor storage and exact backup safety."""
from pathlib import Path

import pytest

from game_archive_manager.core.application_layout import ApplicationLayout
from game_archive_manager.library.application_title_storage import ApplicationTitleStorage
from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.pre_import_backup import PreImportBackup
from game_archive_manager.library.version_transfer import execute_version_transfer
from game_archive_manager.library.version_transfer_preview import preview_version_transfer


@pytest.fixture
def editor(tmp_path):
    layout = ApplicationLayout.standard(tmp_path, create=True)
    path = layout.library_database()
    lib = LibraryDatabase(path)
    lib.initialize()
    PhysicalCollection(path).initialize()
    DigitalArchive(path).initialize()
    source = lib.create_game("Source Fixture", "PS2")
    moving = lib.add_version(source, "Wii", "Special")
    destination = lib.create_game("Destination Fixture", "DS")
    storage = ApplicationTitleStorage(layout)
    plan = preview_version_transfer(path, source, destination, moving)
    assert plan.eligible_for_further_review
    return storage, lib, plan


def execute(storage, plan, **kwargs):
    return execute_version_transfer(storage.database, storage.backups, plan,
                                    storage_context=storage,
                                    **dict(confirmed=True, development_mode=True, **kwargs))


def test_application_transfer_retains_validated_snapshot(editor):
    storage, lib, plan = editor
    result = execute(storage, plan)
    backup = storage.checked_operation_backup(Path(result.backup_path))
    PreImportBackup._validate(backup)
    assert plan.version.version_id in {v["id"] for v in lib.list_versions(plan.destination.game_id)}
    assert plan.version.version_id in {v["id"] for v in LibraryDatabase(backup).list_versions(plan.source.game_id)}
    assert set(storage.backups.iterdir()) == {backup}
    with pytest.raises((ValueError, RuntimeError)):
        execute(storage, plan)


def test_unrecognized_files_and_tampered_backup_refuse(editor):
    storage, lib, plan = editor
    unexpected = storage.backups / "unknown.txt"
    unexpected.write_text("retain me")
    before = storage.database.read_bytes()
    with pytest.raises(ValueError, match="Unfamiliar"):
        execute(storage, plan)
    assert storage.database.read_bytes() == before
    assert unexpected.read_text() == "retain me"
    unexpected.unlink()
    result = execute(storage, plan)
    backup = Path(result.backup_path)
    with backup.open("ab") as stream:
        stream.write(b"changed")
    with pytest.raises(ValueError, match="bytes changed"):
        storage.checked_advanced_target(storage.database, storage.backups)
    assert backup.exists()


def test_queue_without_owning_session_refuses(editor):
    storage, lib, plan = editor
    storage.layout.queue_database().write_bytes(b"unadopted")
    before = storage.database.read_bytes()
    with pytest.raises(PermissionError, match="must own"):
        execute(storage, plan)
    assert storage.database.read_bytes() == before
    assert not tuple(storage.backups.iterdir())


def test_storage_refuses_different_database_and_foreign_backup(editor, tmp_path):
    storage, lib, plan = editor
    with pytest.raises(ValueError, match="identity changed"):
        storage.checked_advanced_target(tmp_path / "other.sqlite3", storage.backups)
    with pytest.raises(ValueError, match="identity changed"):
        storage.checked_advanced_target(storage.database, tmp_path)
    assert not tuple(storage.backups.iterdir())

def test_real_dispatcher_allows_unrelated_edits_but_protects_queued_identity(editor):
    from game_archive_manager.library.acquisition_session import AcquisitionSession
    from game_archive_manager.library.artwork_providers import ArtworkResolver
    old, lib, plan = editor
    independent_game = lib.create_game("Independent Fixture", "GBA")
    independent = lib.list_versions(independent_game)[0]["id"]
    with AcquisitionSession(layout=old.layout, destination=None, releases=(), access_rules=(),
                            artwork_resolver=ArtworkResolver([], lambda *a, **k: b""),
                            may_use_artwork=lambda _: False, max_download_bytes=4096,
                            max_extracted_bytes=4096) as session:
        storage = ApplicationTitleStorage(old.layout, session=session)
        session.pipeline.enqueue(independent, {"fixture": True})
        plan = preview_version_transfer(storage.database, plan.source.game_id,
                                        plan.destination.game_id, plan.version.version_id)
        execute(storage, plan)
        # Another unassociated version is now available to move, but the
        # dispatcher holds its exact version identity.
        new_game = lib.create_game("Other Fixture", "PSP")
        queued_version = lib.add_version(new_game, "Wii", "Other")
        session.pipeline.enqueue(queued_version, {"fixture": True})
        plan = preview_version_transfer(storage.database, new_game, independent_game, queued_version)
        assert plan.eligible_for_further_review
        before = storage.database.read_bytes()
        with pytest.raises(ValueError, match="queued or artwork-linked"):
            execute(storage, plan)
        assert storage.database.read_bytes() == before
        assert {job.version_id for job in session.pipeline.jobs()} == {independent, queued_version}
        from game_archive_manager.library.record_deletion import preview_record_deletion, execute_record_deletion
        from game_archive_manager.library.manual_library import preview_manual_edit, execute_manual_edit
        # Standalone artwork is an independent ledger. It protects the stable
        # version even before any cache assignment exists, but preference alone
        # is not an artwork identity change.
        artwork_game = lib.create_game("Artwork Fixture", "PS2")
        art_vid = lib.add_version(artwork_game, "PS3", "")
        session.artwork_pipeline.enqueue_artwork([art_vid])
        deletion = preview_record_deletion(storage.database, artwork_game, version_id=art_vid,
                                           application_policy=True)
        assert deletion.eligible_for_further_review
        before = storage.database.read_bytes()
        with pytest.raises(ValueError, match="Finish queued artwork"):
            execute_record_deletion(storage.database, storage.backups, deletion, confirmed=True,
                                    development_mode=True, storage_context=storage)
        assert storage.database.read_bytes() == before
        preference = preview_manual_edit(storage, "set_preferred", game_id=artwork_game, version_id=art_vid)
        execute_manual_edit(storage, preference, confirmed=True)
        assert session.artwork_pipeline.jobs()[0].version_id == art_vid
        assert next(v for v in lib.list_versions(artwork_game) if v["id"] == art_vid)["is_preferred"]



def test_live_title_advanced_transfer_and_recovery(tmp_path, monkeypatch):
    from PySide6.QtWidgets import QApplication, QMessageBox
    from game_archive_manager.app import MainWindow
    from game_archive_manager.application_startup import initialize_library, open_session
    from game_archive_manager.library.version_transfer_preview import preview_version_transfer
    from game_archive_manager.library.record_deletion import preview_record_deletion
    app = QApplication.instance() or QApplication([])
    layout = ApplicationLayout.standard(tmp_path, create=True)
    path = initialize_library(layout)
    db = LibraryDatabase(path)
    src = db.create_game("Source fixture", "PS2")
    moving = db.add_version(src, "Wii", "Named")
    dest = db.create_game("Destination fixture", "DS")
    unrelated = db.create_game("Removal fixture", "GBA")
    session = open_session(layout)
    window = MainWindow(application_acquisition_session=session)
    panel = window.application_library_view.connected_panel
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: pytest.fail(str(a[1:])))
    try:
        assert panel.open_title_review()
        editor = panel._title_review_window
        assert editor.application_owned
        assert "saved" in editor.destination.text()
        assert editor.open_version_transfer()
        dialog = editor._transfer_dialog
        assert "Application Library" in dialog.windowTitle()
        dialog.source.setCurrentIndex(dialog.source.findData(src))
        dialog.version.setCurrentIndex(dialog.version.findData(moving))
        dialog.destination.setCurrentIndex(dialog.destination.findData(dest))
        assert dialog.review_transfer()
        asks = []
        def approve(*args, **kwargs):
            asks.append(args[2])
            return QMessageBox.StandardButton.Yes
        monkeypatch.setattr(QMessageBox, "question", approve)
        assert dialog.confirm_transfer()
        assert "live application library" in asks[-1].lower()
        assert "no original library" not in asks[-1].lower()
        backup = next(editor._application_storage.backups.glob("master_library.pre_transfer.*.sqlite3"))
        assert moving in {v["id"] for v in db.list_versions(dest)}
        assert "Temporary" not in editor.status.text()
        # Library additions are legitimate live changes, not sandbox tampering.
        db.create_game("Independent import", "PSP")
        deletion = preview_record_deletion(path, unrelated)
        assert deletion.eligible_for_further_review
        removed = editor._execute_reviewed_deletion(path, deletion)
        editor._refresh_after_record_operation(removed, "Removal")
        assert unrelated not in {g["id"] for g in db.list_games()}
        restoration = editor._preview_record_restoration(path, removed.audit_id)
        restored = editor._execute_reviewed_restoration(path, restoration)
        editor._refresh_after_record_operation(restored, "Restoration")
        assert unrelated in {g["id"] for g in db.list_games()}
        assert len(editor.change_report().entries) == 3
        assert editor.show_change_review()
        assert "live" in editor._change_review_text.toPlainText().lower()
        assert backup.is_file()
        assert Path(removed.backup_path).is_file()
    finally:
        window.close()
        app.processEvents()
    assert backup.is_file()

def test_persisted_application_editor_retains_history_after_session_restart(editor):
    from game_archive_manager.application_startup import open_session
    from game_archive_manager.library.session_recovery import session_recovery_history
    old, lib, plan = editor
    with open_session(old.layout) as session:
        store = ApplicationTitleStorage(old.layout, session=session, resume=True)
        baseline = store.create_session_baseline()
        result = execute(store, plan)
        path = Path(result.backup_path)
        assert store.checked_operation_backup(path) == path
    with open_session(old.layout) as session:
        restored = ApplicationTitleStorage(old.layout, session=session, resume=True)
        assert restored.backups == store.backups
        assert restored.checked_baseline() == baseline
        assert restored.checked_operation_backup(path) == path
        assert len(session_recovery_history(baseline,old.database,application_owned=True)) == 1
        path.write_bytes(b"tampered")
        with pytest.raises(ValueError, match="bytes changed"):
            ApplicationTitleStorage(old.layout,session=session,resume=True)

def test_basic_rename_reserves_external_identities_but_allows_unrelated_alias(editor):
    from game_archive_manager.application_startup import open_session
    from game_archive_manager.library.editor_rename import LibraryTitleEditor
    old, lib, plan = editor
    with open_session(old.layout) as session:
        store=ApplicationTitleStorage(old.layout,session=session,resume=True)
        store.create_session_baseline()
        editor=LibraryTitleEditor(store.database,store.backups,development_mode=True,storage_context=store)
        session.pipeline.enqueue(plan.version.version_id,{"fixture":True})
        before=old.database.read_bytes()
        with pytest.raises(ValueError,match="queued or artwork-linked"):
            editor.rename_game(plan.source.game_id,"Invalid rename",confirmed=True)
        assert old.database.read_bytes()==before
        assert editor.add_source_alias(plan.source.game_id,"Alternate",confirmed=True).changed
        assert editor.rename_game(plan.destination.game_id,"Allowed rename",confirmed=True).changed



def test_completed_acquisition_and_artwork_survive_confirmed_rename(editor):
    from PySide6.QtWidgets import QApplication
    from test_local_artwork_cache import image_bytes
    from game_archive_manager.application_startup import open_session
    from game_archive_manager.library.editor_rename import LibraryTitleEditor
    from game_archive_manager.library.local_artwork_cache import _versions
    app = QApplication.instance() or QApplication([])
    old, lib, plan = editor
    vid, gid = plan.version.version_id, plan.source.game_id
    with open_session(old.layout) as session:
        store = ApplicationTitleStorage(old.layout, session=session, resume=True)
        store.create_session_baseline()
        service = LibraryTitleEditor(store.database, store.backups,
                                     development_mode=True, storage_context=store)
        games = session.adapter.load()
        review = session.cache.preview_assignment(games, vid, image_bytes(), source_label="fixture.png")
        assigned = session.cache.assign(games, review, confirmed=True,
                                        front_cover_confirmed=True, rights_confirmed=True)
        job = session.pipeline.enqueue(vid, {"fixture": True})
        for stage in ("download", "extract", "artwork"):
            assert session.pipeline.run_next(stage, lambda _: {"generated": True})
        historic = session.pipeline.jobs()[0]
        assert historic.state == "complete"
        cache_before = session.cache._path.read_bytes()
        queue_before = session.pipeline.path.read_bytes()
        with pytest.raises(ValueError, match="retain the previous title"):
            service.rename_game(gid, "Discarded title", confirmed=True, remember_old_title=False)
        for title in ("Corrected Fixture", "Final Corrected Fixture"):
            assert service.rename_game(gid, title, confirmed=True).changed
            games = session.adapter.load()
            version = _versions(games)[vid]
            assert session.cache.matches_assignment_identity(assigned, version)
            assert vid in session.cache.load(games).images
            assert session.artwork(historic)["status"] == "already_assigned"
        assert session.cache.history(vid) == (assigned,)
        assert session.cache._path.read_bytes() == cache_before
        assert session.pipeline.path.read_bytes() == queue_before
        assert session.pipeline.jobs()[0] == historic
        with pytest.raises(ValueError, match="Only a failed job"):
            session.pipeline.retry(job.job_id)
    with open_session(old.layout) as session:
        games = session.adapter.load()
        assert vid in session.cache.load(games).images
        assert session.cache.history(vid) == (assigned,)
        assert session.pipeline.jobs()[0] == historic
        # A bare SQL title change, even where the identity is otherwise stable,
        # is not an approved correction and must not attach the historic cover.
        import sqlite3
        with sqlite3.connect(old.database) as db:
            db.execute("UPDATE games SET title=? WHERE id=?", ("Unreviewed title", gid))
        assert vid not in session.cache.load(session.adapter.load()).images


@pytest.mark.parametrize("completed_job", [False, True])
def test_linked_ownership_correction_keeps_evidence_and_requires_artwork_review(editor, completed_job, tmp_path):
    from PySide6.QtWidgets import QApplication
    from test_local_artwork_cache import image_bytes
    from game_archive_manager.application_startup import open_session
    from game_archive_manager.library.editor_rename import LibraryTitleEditor
    app = QApplication.instance() or QApplication([])
    old, lib, plan = editor
    vid, gid = plan.version.version_id, plan.source.game_id
    with open_session(old.layout) as session:
        store = ApplicationTitleStorage(old.layout, session=session, resume=True)
        store.create_session_baseline()
        service = LibraryTitleEditor(store.database, store.backups,
                                     development_mode=True, storage_context=store)
        games = session.adapter.load()
        review = session.cache.preview_assignment(games, vid, image_bytes(), source_label="fixture.png")
        assignment = session.cache.assign(games, review, confirmed=True,
                                          front_cover_confirmed=True, rights_confirmed=True)
        assert service.rename_game(gid, "Edited title", confirmed=True).changed
        assert vid in session.cache.load(session.adapter.load()).images
        assert session.cache.history(vid) == (assignment,)
        if completed_job:
            game_file = tmp_path / "synthetic archived version.bin"
            game_file.write_bytes(b"synthetic archived data")
            session.digital.verify_file(vid, game_file)
            registration = session.digital.get_record(vid)
            events = session.digital.history(vid)
            session.pipeline.enqueue(vid, {"fixture": True})
            for stage in ("download", "extract", "artwork"):
                assert session.pipeline.run_next(stage, lambda _: {"generated": True})
            job = session.pipeline.jobs()[0]
            assert job.state == "complete"
        cache_before = session.cache._path.read_bytes()
        queue_before = session.pipeline.path.read_bytes()
        destination = plan.destination.game_id
        transfer = preview_version_transfer(old.database, gid, destination, vid,
                                            narrow_source_aliases=True)
        assert transfer.eligible_for_further_review, transfer.as_text()
        execute(store, transfer)
        assert vid in {v["id"] for v in lib.list_versions(destination)}
        assert vid not in session.cache.load(session.adapter.load()).images
        assert session.cache.history(vid) == (assignment,)
        assert session.cache._path.read_bytes() == cache_before
        assert session.pipeline.path.read_bytes() == queue_before
        if completed_job:
            assert session.pipeline.jobs()[0] == job
            assert session.digital.get_record(vid) == registration
            assert session.digital.history(vid) == events
            assert game_file.read_bytes() == b"synthetic archived data"
        # The title can be corrected again without accidentally assigning the
        # hidden cover from the previous owner. Explicit review can replace it.
        assert service.rename_game(destination, "Corrected destination", confirmed=True).changed
        games = session.adapter.load()
        assert vid not in session.cache.load(games).images
        review = session.cache.preview_assignment(games, vid, image_bytes("blue"), source_label="new.png")
        revised = session.cache.assign(games, review, confirmed=True,
                                       front_cover_confirmed=True, rights_confirmed=True)
        assert revised.revision == assignment.revision + 1
        assert session.cache.history(vid) == (assignment, revised)
        assert vid in session.cache.load(games).images




def test_linked_version_deletion_remains_prohibited(editor):
    from PySide6.QtWidgets import QApplication
    from test_local_artwork_cache import image_bytes
    from game_archive_manager.application_startup import open_session
    from game_archive_manager.library.record_deletion import preview_record_deletion, execute_record_deletion
    app = QApplication.instance() or QApplication([])
    old, lib, plan = editor
    vid, gid = plan.version.version_id, plan.source.game_id
    with open_session(old.layout) as session:
        store = ApplicationTitleStorage(old.layout, session=session, resume=True)
        store.create_session_baseline()
        games = session.adapter.load()
        review = session.cache.preview_assignment(games, vid, image_bytes(), source_label="fixture.png")
        assigned = session.cache.assign(games, review, confirmed=True,
                                        front_cover_confirmed=True, rights_confirmed=True)
        preview = preview_record_deletion(old.database, gid, version_id=vid)
        assert preview.eligible_for_further_review, preview.as_text()
        before = old.database.read_bytes()
        with pytest.raises(ValueError, match="queued or artwork-linked"):
            execute_record_deletion(store.database, store.backups, preview, confirmed=True,
                                    development_mode=True, storage_context=store)
        assert old.database.read_bytes() == before
        assert session.cache.history(vid) == (assigned,)


def test_completed_linked_merge_and_recovery_preserve_external_evidence(tmp_path):
    from PySide6.QtWidgets import QApplication
    from test_local_artwork_cache import image_bytes
    from game_archive_manager.application_startup import open_session
    from game_archive_manager.library.logical_game_merge import execute_logical_game_merge
    from game_archive_manager.library.logical_game_merge_preview import preview_logical_game_merge
    from game_archive_manager.library.logical_game_merge_recovery import preview_merge_recovery, execute_merge_recovery
    app = QApplication.instance() or QApplication([])
    layout = ApplicationLayout.standard(tmp_path, create=True)
    path = layout.library_database()
    lib = LibraryDatabase(path)
    lib.initialize()
    PhysicalCollection(path).initialize()
    DigitalArchive(path).initialize()
    source = lib.create_game("Linked Fixture", "PS2")
    survivor = lib.create_game("linked fixture", "Wii")
    vid = lib.list_versions(source)[0]["id"]
    preferred = lib.list_versions(survivor)[0]["id"]
    with open_session(layout) as session:
        store = ApplicationTitleStorage(layout, session=session, resume=True)
        store.create_session_baseline()
        games = session.adapter.load()
        review = session.cache.preview_assignment(games, vid, image_bytes(), source_label="fixture.png")
        assigned = session.cache.assign(games, review, confirmed=True,
                                        front_cover_confirmed=True, rights_confirmed=True)
        artifact = tmp_path / "Verified fixture.bin"
        artifact.write_bytes(b"synthetic fixture")
        session.digital.verify_file(vid, artifact)
        registration = session.digital.get_record(vid)
        events = session.digital.history(vid)
        session.pipeline.enqueue(vid, {"fixture": True})
        for stage in ("download", "extract", "artwork"):
            assert session.pipeline.run_next(stage, lambda _: {"generated": True})
        historic = session.pipeline.jobs()[0]
        queue_bytes = session.pipeline.path.read_bytes()
        art_bytes = session.cache._path.read_bytes()
        plan = preview_logical_game_merge(path, source, survivor, preferred_version_id=preferred)
        assert plan.eligible_for_further_review, plan.as_text()
        result = execute_logical_game_merge(path, store.backups, plan, confirmed=True,
                                            development_mode=True, storage_context=store)
        assert vid in {v["id"] for v in lib.list_versions(survivor)}
        assert vid not in session.cache.load(session.adapter.load()).images
        review = preview_merge_recovery(path, result.backup_path, result.audit_id)
        execute_merge_recovery(path, store.backups, review, confirmed=True,
                               development_mode=True, storage_context=store)
        assert vid in {v["id"] for v in lib.list_versions(source)}
        assert vid in session.cache.load(session.adapter.load()).images
        assert session.cache.history(vid) == (assigned,)
        assert session.cache._path.read_bytes() == art_bytes
        assert session.pipeline.path.read_bytes() == queue_bytes
        assert session.pipeline.jobs()[0] == historic
        assert session.digital.get_record(vid) == registration
        assert session.digital.history(vid) == events
        assert artifact.read_bytes() == b"synthetic fixture"
