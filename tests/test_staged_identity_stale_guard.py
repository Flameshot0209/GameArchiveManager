"""A changed stored library must not leave old staged candidate advice actionable."""
from __future__ import annotations

from hashlib import sha256
import sqlite3

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.import_workflow_demo import prepare_demo_environment
from game_archive_manager.library.import_workflow_view import ExecutableImportReviewPanel
from game_archive_manager.library.staged_identity_review import (
    saved_identity_snapshot_current,
)


@pytest.fixture(autouse=True)
def qtapp():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def session(tmp_path):
    path, source = prepare_demo_environment(tmp_path)
    panel = ExecutableImportReviewPanel(path, tmp_path / "backups")
    panel.load_file(source)
    index = panel.filter.mapFromSource(panel.model.index(0, 0))
    assert index.isValid()
    panel.table.setCurrentIndex(index)
    panel.table.selectRow(index.row())
    yield panel, path, source, tmp_path
    panel.close()


def test_unchanged_library_is_current_and_does_not_authorize_import(session):
    panel, path, source, root = session
    original_db = sha256(path.read_bytes()).hexdigest()
    original_source = sha256(source.read_bytes()).hexdigest()
    assert saved_identity_snapshot_current(
        path, existing_games=panel.draft.existing_games,
        existing_aliases=panel.draft.existing_aliases)
    assert "Candidate game ID:" in panel.details.toPlainText()
    assert panel.recheck_evidence_button.isEnabled()
    panel.recheck_evidence_button.click()
    assert "STORED LIBRARY CHANGED" not in panel.details.toPlainText()
    assert panel.draft.summary().unresolved == 4
    assert sha256(path.read_bytes()).hexdigest() == original_db
    assert sha256(source.read_bytes()).hexdigest() == original_source
    assert not (root / "backups").exists()


def test_external_saved_title_change_hides_old_candidate_until_new_plan(session, monkeypatch):
    panel, path, source, root = session
    original_source = sha256(source.read_bytes()).hexdigest()
    prior_decisions = tuple(panel.draft.decision_for(r.source_row) for r in panel.session.plan.rows)
    with sqlite3.connect(path) as db:
        db.execute("UPDATE games SET title='Renamed Elsewhere' WHERE title='Example Adventure'")
    changed_hash = sha256(path.read_bytes()).hexdigest()
    assert not saved_identity_snapshot_current(
        path, existing_games=panel.draft.existing_games,
        existing_aliases=panel.draft.existing_aliases)
    panel.recheck_evidence_button.click()
    detail = panel.details.toPlainText()
    assert "STORED LIBRARY CHANGED OR UNAVAILABLE" in detail
    assert "Original title: Example Adventure" in detail
    assert "Original console: PS2" in detail
    assert panel.session.plan.source_sha256 in detail
    assert f"Source row: {panel.session.plan.rows[0].source_row}" in detail
    assert "Candidate game ID:" not in detail
    assert "Saved title: Example Adventure" not in detail
    assert tuple(panel.draft.decision_for(r.source_row) for r in panel.session.plan.rows) == prior_decisions
    messages = []
    monkeypatch.setattr(QMessageBox, "warning",
                        lambda *args: messages.append(args[2]))
    assert not panel.execute_import()
    assert messages and "Reload" in messages[0]
    assert sha256(path.read_bytes()).hexdigest() == changed_hash
    assert sha256(source.read_bytes()).hexdigest() == original_source
    assert not (root / "backups").exists()
    # A fresh import plan obtains a fresh library snapshot but does not
    # inherit the old approvals or magically match a renamed title.
    panel.load_file(source)
    index = panel.filter.mapFromSource(panel.model.index(0, 0))
    panel.table.setCurrentIndex(index)
    panel.table.selectRow(index.row())
    assert "STORED LIBRARY CHANGED" not in panel.details.toPlainText()
    assert panel.draft.summary().unresolved == 4
    assert sha256(path.read_bytes()).hexdigest() == changed_hash


def test_external_version_edition_change_invalidates_same_saved_title(session):
    panel, path, _, _ = session
    with sqlite3.connect(path) as db:
        db.execute("UPDATE game_versions SET edition='Updated edition'")
    panel._refresh_selection()
    detail = panel.details.toPlainText()
    assert "STORED LIBRARY CHANGED OR UNAVAILABLE" in detail
    assert "Candidate game ID:" not in detail


def test_unavailable_library_fails_closed_without_database_writes(session, monkeypatch):
    panel, path, source, root = session
    old_hash = sha256(path.read_bytes()).hexdigest()
    original_source = sha256(source.read_bytes()).hexdigest()
    # Verify a missing stored-library destination hides previous matches.
    renamed = root / "temporarily_unavailable.sqlite3"
    path.rename(renamed)
    panel.recheck_evidence_button.click()
    assert "STORED LIBRARY CHANGED OR UNAVAILABLE" in panel.details.toPlainText()
    assert "Candidate game ID:" not in panel.details.toPlainText()
    path_returned = not path.exists()
    renamed.rename(path)
    assert path_returned
    # The stale state is latched: returning the same bytes does not silently
    # validate a previous import decision or restore old candidate advice.
    panel.recheck_evidence_button.click()
    assert "STORED LIBRARY CHANGED OR UNAVAILABLE" in panel.details.toPlainText()
    assert sha256(path.read_bytes()).hexdigest() == old_hash
    assert sha256(source.read_bytes()).hexdigest() == original_source
    assert not (root / "backups").exists()


def test_execute_checks_stale_even_with_no_selected_row(session, monkeypatch):
    panel, path, source, root = session
    panel.table.clearSelection()
    panel.table.setCurrentIndex(panel.model.index(-1, -1))
    with sqlite3.connect(path) as db:
        db.execute("UPDATE games SET title='Other title'")
    old_db_hash = sha256(path.read_bytes()).hexdigest()
    original_source = sha256(source.read_bytes()).hexdigest()
    calls = []
    monkeypatch.setattr(QMessageBox, "warning",
                        lambda *args: calls.append(args[1]))
    assert panel.execute_import() is False
    assert calls and calls[0] == "Import Review Outdated"
    assert sha256(path.read_bytes()).hexdigest() == old_db_hash
    assert sha256(source.read_bytes()).hexdigest() == original_source
    assert not (root / "backups").exists()
