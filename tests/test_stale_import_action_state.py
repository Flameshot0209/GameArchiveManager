"""Stale saved-game evidence must disable the import action in the GUI footer."""
from __future__ import annotations

from hashlib import sha256
import sqlite3

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from game_archive_manager.library.import_workflow_demo import prepare_demo_environment
from game_archive_manager.library.import_workflow_view import ExecutableImportReviewPanel


@pytest.fixture
def ready_review(tmp_path):
    app = QApplication.instance() or QApplication([])
    database, source = prepare_demo_environment(tmp_path)
    panel = ExecutableImportReviewPanel(database, tmp_path / "backups")
    panel.load_file(source)
    index = panel.filter.mapFromSource(panel.model.index(0, 0))
    assert index.isValid()
    panel.table.setCurrentIndex(index)
    panel.table.selectRow(index.row())
    # The import button is normally actionable when every row has an explicit
    # decision, even if all decisions are Skip. This is a disposable draft.
    for row in panel.session.plan.rows:
        panel.draft.skip(row.source_row)
    panel._refresh_summary()
    assert panel.draft.summary().ready
    assert panel.execute_button.isEnabled()
    yield panel, database, source, tmp_path
    panel.close()


def _external_rename(database):
    with sqlite3.connect(database) as conn:
        changed = conn.execute(
            "UPDATE games SET title='Changed Outside Review' "
            "WHERE title='Example Adventure'"
        ).rowcount
    assert changed == 1


def test_recheck_disables_ready_import_and_preserves_data(ready_review, monkeypatch):
    panel, database, source, root = ready_review
    original_source = sha256(source.read_bytes()).hexdigest()
    previous_decisions = tuple(
        panel.draft.decision_for(row.source_row)
        for row in panel.session.plan.rows
    )
    _external_rename(database)
    changed_database = sha256(database.read_bytes()).hexdigest()

    panel.recheck_evidence_button.click()

    assert panel._staged_evidence_stale
    assert not panel.execute_button.isEnabled()
    assert "Import review outdated" in panel.execution_status.text()
    assert "Reload the spreadsheet review" in panel.execution_status.text()
    assert "Ready for final confirmation." not in panel.execution_status.text()
    assert "Candidate game ID:" not in panel.details.toPlainText()
    assert "Original title: Example Adventure" in panel.details.toPlainText()
    assert tuple(
        panel.draft.decision_for(row.source_row)
        for row in panel.session.plan.rows
    ) == previous_decisions

    # Even direct invocation of the method must remain independently guarded.
    warnings = []
    monkeypatch.setattr(QMessageBox, "warning",
                        lambda _parent, title, message: warnings.append((title, message)))
    assert not panel.execute_import()
    assert len(warnings) == 1
    assert warnings[0][0] == "Import Review Outdated"

    panel._refresh_summary()
    assert not panel.execute_button.isEnabled()
    assert "Import review outdated" in panel.execution_status.text()
    assert sha256(database.read_bytes()).hexdigest() == changed_database
    assert sha256(source.read_bytes()).hexdigest() == original_source
    assert not (root / "backups").exists()


def test_new_source_review_reenables_ready_action_only_after_new_decisions(ready_review):
    panel, database, source, root = ready_review
    _external_rename(database)
    panel.recheck_evidence_button.click()
    assert not panel.execute_button.isEnabled()

    # A fresh review discards the old approvals and returns to an unresolved
    # draft, so it must NOT immediately enable importing again.
    panel.load_file(source)
    assert not panel._staged_evidence_stale
    assert panel.draft.summary().unresolved == len(panel.session.plan.rows)
    assert not panel.execute_button.isEnabled()
    assert "Import review outdated" not in panel.execution_status.text()

    for row in panel.session.plan.rows:
        panel.draft.skip(row.source_row)
    panel._refresh_summary()
    assert panel.execute_button.isEnabled()
    assert panel.execution_status.text() == "Ready for final confirmation."
    assert not (root / "backups").exists()


def test_stale_footer_survives_refresh_without_selected_row(ready_review):
    panel, database, source, root = ready_review
    _external_rename(database)
    panel.recheck_evidence_button.click()
    panel.table.clearSelection()
    panel.table.setCurrentIndex(panel.model.index(-1, -1))
    panel._refresh_summary()

    assert panel._staged_evidence_stale
    assert not panel.execute_button.isEnabled()
    assert "Import review outdated" in panel.execution_status.text()
    assert not (root / "backups").exists()
