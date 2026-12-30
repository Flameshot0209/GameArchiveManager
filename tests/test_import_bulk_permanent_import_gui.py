"""Final bulk title import: one permanent confirmation and atomic source provenance."""
from __future__ import annotations

import csv
import json
import os
import sqlite3

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtWidgets import QApplication, QDialog, QPlainTextEdit, QMessageBox

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.main_import_dialog import DevelopmentLibraryImportDialog


@pytest.fixture
def host(tmp_path):
    app = QApplication.instance() or QApplication([])
    db = tmp_path / "disposable.sqlite3"
    LibraryDatabase(db).initialize()
    DigitalArchive(db).initialize()
    PhysicalCollection(db).initialize()
    dialog = DevelopmentLibraryImportDialog(db, tmp_path / "backups")
    yield dialog.review, db, tmp_path
    dialog.close()


def source_file(path, rows=None):
    if rows is None:
        rows = [("Bulk Alpha (PS5)", "PS5", "No"),
                ("Bulk Beta (PS5)", "PS5", "Yes"),
                ("Bulk Gamma", "PSP", "No")]
    with path.open("w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(("Game Title", "Preferred Platform", "Downloaded / Archived"))
        w.writerows(rows)
    return path


def stage_bulk(review, path, monkeypatch):
    review.load_file(path)
    assert review.draft.summary().ready
    review.table.selectAll()
    assert set(review._selected_source_rows()) == {2, 3, 4}
    monkeypatch.setattr(review, "_confirm_bulk_title_preview", lambda *_: True)
    assert review.accept_selected_suggested_titles()
    assert review.draft.display_title_changes() == {2: "Bulk Alpha", 3: "Bulk Beta"}


def take_final_dialog(monkeypatch, accept: bool):
    previews = []

    def intercept(dialog):
        assert dialog.objectName() == "confirmPermanentImport"
        area = dialog.findChild(QPlainTextEdit, "permanentImportPreview")
        assert area is not None and area.isReadOnly()
        assert area.verticalScrollBar() is not None
        previews.append(area.toPlainText())
        return (QDialog.DialogCode.Accepted if accept
                else QDialog.DialogCode.Rejected)

    monkeypatch.setattr(QDialog, "exec", intercept)
    monkeypatch.setattr(QMessageBox, "information",
                        lambda *_args, **_kwargs: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "critical",
                        lambda *_args, **_kwargs: QMessageBox.StandardButton.Ok)
    return previews


def test_final_cancel_shows_every_override_and_writes_nothing(host, monkeypatch):
    review, db, root = host
    source = source_file(root / "cancel.csv")
    original = source.read_bytes()
    stage_bulk(review, source, monkeypatch)
    previews = take_final_dialog(monkeypatch, False)

    assert not review.execute_import()
    assert len(previews) == 1
    text = previews[0]
    assert str(db) in text
    assert "Approved display-title changes: 2" in text
    assert "Source row 2 [PS5]" in text
    assert "Original: Bulk Alpha (PS5)" in text
    assert "Import title: Bulk Alpha" in text
    assert "Source row 3 [PS5]" in text
    assert "Original: Bulk Beta (PS5)" in text
    assert "Import title: Bulk Beta" in text
    assert not LibraryDatabase(db).list_games()
    assert not (root / "backups").exists()
    assert not review._finalized
    assert review.draft.display_title_changes() == {2: "Bulk Alpha", 3: "Bulk Beta"}
    assert source.read_bytes() == original


def test_confirm_bulk_titles_persist_with_original_source_and_single_backup(host, monkeypatch):
    review, db, root = host
    source = source_file(root / "persist.csv")
    original = source.read_bytes()
    stage_bulk(review, source, monkeypatch)
    previews = take_final_dialog(monkeypatch, True)

    assert review.execute_import()
    assert len(previews) == 1
    assert review._finalized
    games = LibraryDatabase(db).list_games()
    assert sorted(g["title"] for g in games) == ["Bulk Alpha", "Bulk Beta", "Bulk Gamma"]
    by_title = {g["title"]: g for g in games}
    for title, console in (("Bulk Alpha", "PS5"), ("Bulk Beta", "PS5"),
                           ("Bulk Gamma", "PSP")):
        versions = LibraryDatabase(db).list_versions(by_title[title]["id"])
        assert len(versions) == 1
        assert versions[0]["platform"] == console
    with sqlite3.connect(db) as conn:
        saved = conn.execute("""
            SELECT source_row, title_snapshot, platform_snapshot, raw_cells_json,
                   game_id, version_id
            FROM spreadsheet_import_rows ORDER BY source_row
        """).fetchall()
        assert len(saved) == 3
        for number, original_title, platform, raw, game_id, version_id in saved:
            assert original_title == {2: "Bulk Alpha (PS5)", 3: "Bulk Beta (PS5)",
                                      4: "Bulk Gamma"}[number]
            assert json.loads(raw)[0] == original_title
            assert platform == {2: "PS5", 3: "PS5", 4: "PSP"}[number]
            assert conn.execute("SELECT COUNT(*) FROM game_versions WHERE id=? AND game_id=?",
                                (version_id, game_id)).fetchone()[0] == 1
    backups = list((root / "backups").iterdir())
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as backup:
        assert backup.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert backup.execute("SELECT COUNT(*) FROM games").fetchone()[0] == 0
    assert source.read_bytes() == original


def test_changed_spreadsheet_after_bulk_staging_blocks_all_writes(host, monkeypatch):
    review, db, root = host
    source = source_file(root / "stale.csv")
    stage_bulk(review, source, monkeypatch)
    source.write_bytes(source.read_bytes() + b"\n")
    previews = take_final_dialog(monkeypatch, True)

    assert not review.execute_import()
    assert len(previews) == 1
    assert not review._finalized
    assert not LibraryDatabase(db).list_games()
    assert not (root / "backups").exists()


def test_late_live_identity_collision_blocks_entire_bulk_import(host, monkeypatch):
    review, db, root = host
    source = source_file(root / "collision.csv")
    original = source.read_bytes()
    stage_bulk(review, source, monkeypatch)
    external_id = LibraryDatabase(db).create_game("Bulk Alpha", "PS5")
    previews = take_final_dialog(monkeypatch, True)
    warnings = []
    monkeypatch.setattr(
        QMessageBox, "warning",
        lambda _parent, title, message: warnings.append((title, message)),
    )

    # PR42 invalidates advisory candidate evidence before permanent confirmation.
    # The old test's unmocked modal warning hung the offscreen full suite.
    assert not review.execute_import()
    assert previews == []
    assert len(warnings) == 1
    assert warnings[0][0] == "Import Review Outdated"
    assert "Reload" in warnings[0][1]
    assert review._staged_evidence_stale
    assert not review._finalized
    games = LibraryDatabase(db).list_games()
    assert len(games) == 1 and games[0]["id"] == external_id
    assert not (root / "backups").exists()
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name='spreadsheet_import_rows'").fetchone()[0] == 0
    assert source.read_bytes() == original


def test_scrollable_final_preview_contains_every_override(host, monkeypatch):
    review, db, root = host
    rows = [(f"Bulk Game {number:03d} (PS5)", "PS5", "No") for number in range(35)]
    source = source_file(root / "many.csv", rows)
    original = source.read_bytes()
    review.load_file(source)
    assert review.draft.summary().ready
    for row in review.draft.plan.rows:
        review.draft.set_display_title(row.source_row, row.title_or_package.removesuffix(" (PS5)"))
    previews = take_final_dialog(monkeypatch, False)

    assert not review.execute_import()
    assert len(previews) == 1
    assert previews[0].count("  Import title:") == 35
    assert "Source row 2 [PS5]" in previews[0]
    assert "Source row 36 [PS5]" in previews[0]
    assert not LibraryDatabase(db).list_games()
    assert not (root / "backups").exists()
    assert source.read_bytes() == original
