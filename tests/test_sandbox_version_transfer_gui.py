"""User-facing transfer and audit reconciliation in disposable SQLite copies."""
from contextlib import closing
from hashlib import sha256
from pathlib import Path
import sqlite3

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel
from game_archive_manager.library.editor_view import TitleEditorPanel
from game_archive_manager.library.version_transfer_preview import preview_version_transfer
from game_archive_manager.library.version_transfer import execute_version_transfer


@pytest.fixture
def qapp():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def sample(tmp_path):
    path = tmp_path / "synthetic.sqlite3"
    core = LibraryDatabase(path)
    core.initialize()
    source = core.create_game("A Source Adventure", "PS2")
    preferred = core.list_versions(source)[0]["id"]
    moving = core.add_version(source, "Wii", "Special Edition")
    dest = core.create_game("B Destination Quest", "PS3")
    target = core.list_versions(dest)[0]["id"]
    third = core.create_game("C Other Game", "GBA")
    PhysicalCollection(path).initialize()
    PhysicalCollection(path).set_copies(moving, "Sample Owner", 2)
    DigitalArchive(path).initialize()
    DigitalArchive(path).mark_imported_verified(moving)
    return path, source, dest, third, preferred, moving, target


def _hash(path):
    return sha256(Path(path).read_bytes()).hexdigest()


def _choose(combo, value):
    index = combo.findData(value)
    assert index >= 0
    combo.setCurrentIndex(index)


def _dialog(editor, source, dest, moving, replacement=None):
    assert editor.open_version_transfer()
    dialog = editor._transfer_dialog
    _choose(dialog.source, source)
    _choose(dialog.version, moving)
    _choose(dialog.destination, dest)
    if replacement is not None:
        _choose(dialog.replacement, replacement)
    assert dialog.review_transfer()
    return dialog


def _rows(path, table):
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as db:
        return tuple(sorted(db.execute(f'SELECT * FROM "{table}"'), key=repr))


def test_only_disposable_editor_exposes_transfer(qapp, tmp_path, sample):
    path, *_ = sample
    before = _hash(path)
    reader = TitleEditorPanel(path, tmp_path / "reader_backups", development_mode=False)
    ordinary = TitleEditorPanel(path, tmp_path / "ordinary_backups", development_mode=True)
    try:
        assert not hasattr(reader, "transfer_button")
        assert not hasattr(ordinary, "transfer_button")
        assert "version transfers are unavailable" in reader.transfer_notice.text()
        assert _hash(path) == before
    finally:
        reader.close()
        ordinary.close()


def test_native_click_workflow_preserves_original_and_reports_transfer(qapp, sample, monkeypatch):
    path, source, dest, _, preferred, moving, target = sample
    original = _hash(path)
    editor = DisposableTitleEditorPanel(path)
    root = editor.service.database_path.parent
    baseline = _hash(editor._sandbox_baseline)
    working = editor.service.database_path
    before = _hash(working)
    attachments = {name: _rows(working, name) for name in
                   ("physical_copies", "digital_records", "digital_events")}
    questions = []
    def confirm(*args):
        questions.append(args)
        return QMessageBox.StandardButton.Yes
    monkeypatch.setattr(QMessageBox, "question", confirm)
    try:
        editor.show()
        qapp.processEvents()
        assert editor.transfer_button.isVisible()
        QTest.mouseClick(editor.transfer_button, Qt.MouseButton.LeftButton)
        dialog = editor._transfer_dialog
        assert dialog is not None and dialog.isVisible()
        _choose(dialog.source, source)
        _choose(dialog.version, moving)
        _choose(dialog.destination, dest)
        assert not dialog.execute_button.isEnabled()
        assert not dialog.replacement.isEnabled()
        QTest.mouseClick(dialog.preview_button, Qt.MouseButton.LeftButton)
        assert dialog.details.isReadOnly()
        assert "Wii / Special Edition" in dialog.details.toPlainText()
        assert "physical_copies" in dialog.details.toPlainText()
        assert moving in dialog.details.toPlainText()
        assert dialog.execute_button.isEnabled()
        assert _hash(working) == before
        QTest.mouseClick(dialog.execute_button, Qt.MouseButton.LeftButton)
        qapp.processEvents()
        assert len(questions) == 1
        assert questions[0][-1] == QMessageBox.StandardButton.No
        assert not dialog.isVisible()
        assert editor._game_id() == dest
        core = LibraryDatabase(working)
        assert [v["id"] for v in core.list_versions(source)] == [preferred]
        assert {v["id"]: v["is_preferred"] for v in core.list_versions(dest)} == {target: 1, moving: 0}
        assert all(_rows(working, name) == rows for name, rows in attachments.items())
        report = editor.change_report()
        assert report.change_count == 1
        assert len(report.transferred_versions) == 1
        assert moving in report.transferred_versions[0]
        assert not report.changed_preferences
        assert len(report.operations) == 1 and "transfer_version" in report.operations[0]
        assert editor.show_change_review()
        qapp.processEvents()
        assert "Transferred console versions (1)" in editor._change_review_text.toPlainText()
        assert "A Source Adventure" in editor._change_review_text.toPlainText()
        assert "B Destination Quest" in editor._change_review_text.toPlainText()
        assert "No changes are saved" in editor._change_review_text.toPlainText()
        assert len(list((root / "backups").glob("master_library.pre_transfer.*.sqlite3"))) == 1
        assert _hash(path) == original
        assert _hash(editor._sandbox_baseline) == baseline
    finally:
        editor.close()
    assert not root.exists()
    assert _hash(path) == original


def test_preferred_transfer_requires_explicit_replacement_and_reports_preference(qapp, sample, monkeypatch):
    path, source, dest, _, preferred, moving, _ = sample
    editor = DisposableTitleEditorPanel(path)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
    try:
        dialog = _dialog(editor, source, dest, preferred)
        assert dialog.replacement.isEnabled()
        assert "Choose an explicit remaining source version" in dialog.details.toPlainText()
        assert not dialog.execute_button.isEnabled()
        _choose(dialog.replacement, moving)
        assert dialog.preview is None
        assert dialog.review_transfer() and dialog.execute_button.isEnabled()
        assert dialog.confirm_transfer()
        report = editor.change_report()
        assert len(report.transferred_versions) == len(report.changed_preferences) == 1
        assert report.change_count == 2
        assert preferred in report.changed_preferences[0]
        assert moving in report.changed_preferences[0]
    finally:
        editor.close()


def test_decline_confirmation_and_changed_selection_never_write(qapp, sample, monkeypatch):
    path, source, dest, third, _, moving, _ = sample
    editor = DisposableTitleEditorPanel(path)
    working = editor.service.database_path
    before = _hash(working)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.No)
    try:
        dialog = _dialog(editor, source, dest, moving)
        assert dialog.execute_button.isEnabled()
        assert not dialog.confirm_transfer()
        assert "cancelled" in dialog.status.text()
        _choose(dialog.destination, third)
        assert dialog.preview is None and not dialog.execute_button.isEnabled()
        assert not dialog.confirm_transfer()
        assert _hash(working) == before
        assert not editor.service.backup_directory.exists()
    finally:
        editor.close()


def test_stale_review_refused_after_modal_confirmation(qapp, sample, monkeypatch):
    path, source, dest, _, _, moving, _ = sample
    editor = DisposableTitleEditorPanel(path)
    working = editor.service.database_path
    original = _hash(path)
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning", lambda *a: warnings.append(a))
    try:
        dialog = _dialog(editor, source, dest, moving)
        # Legitimate independent editor change, with corresponding audit.
        def confirm(*args):
            editor.service.rename_game(dest, "New Destination", confirmed=True)
            return QMessageBox.StandardButton.Yes
        monkeypatch.setattr(QMessageBox, "question", confirm)
        assert not dialog.confirm_transfer()
        assert "changed since transfer review" in dialog.status.text()
        assert warnings
        assert dialog.preview is None and not dialog.execute_button.isEnabled()
        assert moving in {v["id"] for v in LibraryDatabase(working).list_versions(source)}
        assert not list(editor.service.backup_directory.glob("master_library.pre_transfer.*"))
        assert _hash(path) == original
    finally:
        editor.close()


def test_duplicate_console_blocker_is_visible(qapp, sample, monkeypatch):
    path, source, dest, _, _, moving, _ = sample
    LibraryDatabase(path).add_version(dest, "Wii")
    editor = DisposableTitleEditorPanel(path)
    try:
        dialog = _dialog(editor, source, dest, moving)
        assert "Destination already has this console" in dialog.details.toPlainText()
        assert not dialog.execute_button.isEnabled()
        assert not dialog.confirm_transfer()
        assert not editor.service.backup_directory.exists()
    finally:
        editor.close()


def test_report_refuses_unaudited_owner_change(qapp, sample):
    path, source, dest, _, _, moving, _ = sample
    editor = DisposableTitleEditorPanel(path)
    try:
        with closing(sqlite3.connect(editor.service.database_path)) as db, db:
            db.execute("UPDATE game_versions SET game_id=? WHERE id=?", (dest, moving))
        with pytest.raises(ValueError, match="outside title-editor scope"):
            editor.change_report()
    finally:
        editor.close()


def test_report_refuses_unaudited_preference_change(qapp, sample):
    path, source, _, _, _, moving, _ = sample
    editor = DisposableTitleEditorPanel(path)
    try:
        LibraryDatabase(editor.service.database_path).set_preferred_version(source, moving)
        with pytest.raises(ValueError, match="outside title-editor scope"):
            editor.change_report()
    finally:
        editor.close()


def test_round_trip_transfer_is_zero_net_but_retains_audits(qapp, sample):
    path, source, dest, _, _, moving, _ = sample
    editor = DisposableTitleEditorPanel(path)
    try:
        working = editor.service.database_path
        for start, end in ((source, dest), (dest, source)):
            plan = preview_version_transfer(working, start, end, moving)
            editor._execute_reviewed_transfer(working, plan)
        report = editor.change_report()
        assert report.change_count == 0
        assert not report.transferred_versions and not report.changed_preferences
        assert len(report.operations) == 2
    finally:
        editor.close()


def test_report_refuses_attachment_changes_even_with_valid_transfer(qapp, sample):
    path, source, dest, _, _, moving, _ = sample
    editor = DisposableTitleEditorPanel(path)
    try:
        working = editor.service.database_path
        editor._execute_reviewed_transfer(
            working, preview_version_transfer(working, source, dest, moving)
        )
        PhysicalCollection(working).set_copies(moving, "Sample Owner", 99)
        with pytest.raises(ValueError, match="outside title-editor scope"):
            editor.change_report()
    finally:
        editor.close()


def test_report_refuses_missing_or_changed_transfer_audit(qapp, sample):
    path, source, dest, _, _, moving, _ = sample
    editor = DisposableTitleEditorPanel(path)
    try:
        working = editor.service.database_path
        editor._execute_reviewed_transfer(
            working, preview_version_transfer(working, source, dest, moving)
        )
        with closing(sqlite3.connect(working)) as db, db:
            db.execute("UPDATE gam_editor_audit SET after_json='{}' WHERE operation='transfer_version'")
        with pytest.raises(ValueError, match="outside title-editor scope"):
            editor.change_report()
    finally:
        editor.close()


def test_preexisting_transfer_history_not_counted(qapp, sample, tmp_path):
    path, source, dest, _, _, moving, _ = sample
    plan = preview_version_transfer(path, source, dest, moving)
    execute_version_transfer(path, tmp_path / "history_backups", plan,
                             confirmed=True, development_mode=True)
    before = _hash(path)
    editor = DisposableTitleEditorPanel(path)
    try:
        assert editor.change_report().change_count == 0
        assert not editor.change_report().operations
        assert _hash(path) == before
    finally:
        editor.close()


def test_disposable_target_guard_refuses_original_and_baseline(qapp, sample):
    path, *_ = sample
    editor = DisposableTitleEditorPanel(path)
    try:
        for forbidden in (path, editor._sandbox_baseline):
            with pytest.raises(PermissionError, match="not the isolated"):
                editor._check_transfer_target(forbidden)
    finally:
        editor.close()
