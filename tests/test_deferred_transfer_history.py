"""Saved Review Later records survive transfers without authorizing identity changes."""
from contextlib import closing
from pathlib import Path
import sqlite3

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel
from game_archive_manager.library.title_reconciliation import scan_library_titles
from game_archive_manager.library.version_transfer_preview import preview_version_transfer
from game_archive_manager.library.version_transfer import execute_version_transfer


@pytest.fixture
def case(tmp_path):
    path = tmp_path / "library.sqlite3"
    core = LibraryDatabase(path)
    core.initialize()
    source = core.create_game("Sample Adventure", "PS2")
    moving = core.add_version(source, "Wii")
    dest = core.create_game("Destination Quest", "PS3")
    other = core.create_game("Sample Adventure", "GBA")
    editor = LibraryTitleEditor(path, tmp_path / "edit_backups", development_mode=True)
    return path, core, source, dest, other, moving, editor


def _defer(case):
    path, _, source, _, other, _, editor = case
    item = next(r for r in scan_library_titles(path).recommendations
                if set(r.game_ids) == {source, other})
    result = editor.review_later(item.game_ids, item.kind, item.evidence_signature,
                                 reason="Compare versions later", confirmed=True)
    return item, result.decision_id


def _rows(path, table):
    with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as db:
        return tuple(sorted(db.execute(f'SELECT * FROM "{table}"'), key=repr))


def _preview(case):
    path, _, source, dest, _, moving, _ = case
    return preview_version_transfer(path, source, dest, moving)


def _execute(case, plan=None):
    path = case[0]
    return execute_version_transfer(path, path.parent / "transfer_backups",
                                    plan if plan is not None else _preview(case),
                                    confirmed=True, development_mode=True)


def test_current_deferral_preserved_and_changed_recommendation_resurfaces(case):
    path, _, source, dest, other, moving, _ = case
    item, decision = _defer(case)
    assert any(r.evidence_signature == item.evidence_signature for r in scan_library_titles(path).deferred)
    tables = ("gam_editor_deferred", "gam_editor_deferred_subjects")
    rows = {table: _rows(path, table) for table in tables}
    before = path.read_bytes()
    preview = _preview(case)
    assert preview.eligible_for_further_review, preview.as_text()
    assert len(preview.preserved_deferrals) == 1
    assert preview.preserved_deferrals[0].decision_id == decision
    assert "Saved Review Later decisions preserved" in preview.as_text()
    assert path.read_bytes() == before
    result = _execute(case, preview)
    assert all(_rows(path, t) == saved for t, saved in rows.items())
    assert all(_rows(Path(result.backup_path), t) == saved for t, saved in rows.items())
    report = scan_library_titles(path)
    assert any(r.decision_id == decision for r in report.obsolete_deferred)
    renewed = next(r for r in report.recommendations if set(r.game_ids) == {source, other})
    assert renewed.evidence_signature != item.evidence_signature
    reverse = preview_version_transfer(path, dest, source, moving)
    assert reverse.eligible_for_further_review, reverse.as_text()
    _execute(case, reverse)
    assert any(r.evidence_signature == item.evidence_signature for r in scan_library_titles(path).deferred)
    assert all(_rows(path, t) == saved for t, saved in rows.items())


def test_previously_obsolete_deferral_remains_history(case):
    path, _, source, _, _, _, editor = case
    _, decision = _defer(case)
    editor.rename_game(source, "Different Adventure", remember_old_title=False, confirmed=True)
    assert any(r.decision_id == decision for r in scan_library_titles(path).obsolete_deferred)
    plan = _preview(case)
    assert plan.eligible_for_further_review, plan.as_text()
    assert plan.preserved_deferrals[0].decision_id == decision
    _execute(case, plan)
    assert any(r.decision_id == decision for r in scan_library_titles(path).obsolete_deferred)


@pytest.mark.parametrize("relation", ["source_destination", "source_other", "destination_other"])
def test_keep_separate_is_not_overridden(case, relation):
    path, _, source, dest, other, _, editor = case
    _defer(case)
    pair = {"source_destination": (source, dest), "source_other": (source, other),
            "destination_other": (dest, other)}[relation]
    editor.keep_separate(*pair, reason="Explicit separate identities", confirmed=True)
    before = path.read_bytes()
    plan = _preview(case)
    assert "keep_separate" in {b.code for b in plan.blockers}
    assert len(plan.preserved_deferrals) == 1
    with pytest.raises(ValueError, match="unresolved preflight blockers"):
        _execute(case, plan)
    assert path.read_bytes() == before
    assert not (path.parent / "transfer_backups").exists()


@pytest.mark.parametrize("tamper", ["signature", "title", "edition"])
def test_inconsistent_history_blocks_without_backup(case, tamper):
    import json
    path = case[0]
    _defer(case)
    with closing(sqlite3.connect(path)) as db, db:
        if tamper == "signature":
            db.execute("UPDATE gam_editor_deferred SET evidence_signature=?", ("0" * 64,))
        else:
            evidence = json.loads(db.execute("SELECT evidence_json FROM gam_editor_deferred").fetchone()[0])
            if tamper == "title":
                evidence["games"][0]["title"] = "Unrecorded Title"
            else:
                evidence["games"][0]["versions"][0]["edition"] = "Unrecorded Edition"
            db.execute("UPDATE gam_editor_deferred SET evidence_json=?", (json.dumps(evidence),))
    before = path.read_bytes()
    plan = _preview(case)
    assert "deferred_review" in {b.code for b in plan.blockers}
    with pytest.raises(ValueError, match="unresolved preflight blockers"):
        _execute(case, plan)
    assert path.read_bytes() == before
    assert not (path.parent / "transfer_backups").exists()


def test_changed_saved_reason_invalidates_previous_preview(case):
    path = case[0]
    _defer(case)
    plan = _preview(case)
    assert plan.eligible_for_further_review
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE gam_editor_deferred SET reason='New review note'")
    assert _preview(case).eligible_for_further_review
    before = path.read_bytes()
    with pytest.raises(ValueError, match="changed since transfer review"):
        _execute(case, plan)
    assert path.read_bytes() == before
    assert not (path.parent / "transfer_backups").exists()


def test_cosmetic_history_signature_is_supported(case):
    path, _, source, _, _, _, editor = case
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE games SET title='Sample  Adventure' WHERE id=?", (source,))
    item = next(r for r in scan_library_titles(path).recommendations
                if r.kind == "title_format" and r.game_ids == (source,))
    editor.review_later(item.game_ids, item.kind, item.evidence_signature, confirmed=True)
    plan = _preview(case)
    assert plan.eligible_for_further_review, plan.as_text()
    assert plan.preserved_deferrals[0].kind == "title_format"
    _execute(case, plan)
    assert any(r.kind == "title_format" for r in scan_library_titles(path).obsolete_deferred)


def test_native_disposable_review_preserves_and_displays_historical_decision(case, monkeypatch):
    path, _, source, dest, _, moving, _ = case
    _defer(case)
    original = path.read_bytes()
    app = QApplication.instance() or QApplication([])
    editor = DisposableTitleEditorPanel(path)
    root = editor.service.database_path.parent
    confirmations = []
    try:
        editor.show()
        app.processEvents()
        assert editor.open_version_transfer()
        dialog = editor._transfer_dialog
        for combo, value in ((dialog.source, source), (dialog.version, moving),
                             (dialog.destination, dest)):
            index = combo.findData(value)
            assert index >= 0
            combo.setCurrentIndex(index)
        assert dialog.review_transfer()
        assert "Saved Review Later decisions preserved" in dialog.details.toPlainText()
        assert dialog.execute_button.isEnabled()
        def confirm(*args):
            confirmations.append(args)
            return QMessageBox.StandardButton.Yes
        monkeypatch.setattr(QMessageBox, "question", confirm)
        assert dialog.confirm_transfer()
        assert "saved Review Later decision(s)" in confirmations[0][2]
        assert editor.change_report().change_count == 1
        assert _rows(editor.service.database_path, "gam_editor_deferred") == _rows(path, "gam_editor_deferred")
        assert any("Saved Review Later" in editor.recommendations.topLevelItem(i).text(1)
                   for i in range(editor.recommendations.topLevelItemCount()))
        assert path.read_bytes() == original
    finally:
        editor.close()
    assert not root.exists()
    assert path.read_bytes() == original
