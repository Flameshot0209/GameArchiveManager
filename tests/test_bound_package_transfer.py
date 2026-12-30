"""Real source-backed package imports and transfers, only in temporary libraries."""
from contextlib import closing
from pathlib import Path
import csv
import sqlite3

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.editor_sandbox import DisposableTitleEditorPanel
from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.import_execution import ImportExecutionDraft
from game_archive_manager.library.transactional_import import ImportDecision, execute_approved_import
from game_archive_manager.library.package_intelligence import HEADINGS
from game_archive_manager.library.package_database import (
    apply_approved_packages, prepare_package_draft, read_package_tree, packages_for_game,
)
from game_archive_manager.library.package_import_coordinator import execute_package_aware_import
from game_archive_manager.library.version_transfer_preview import preview_version_transfer
from game_archive_manager.library.version_transfer import execute_version_transfer


def _rows(path, table):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return tuple(sorted(db.execute(f'SELECT * FROM "{table}"'), key=repr))


def _source(path, repeated):
    rows = [("Alpha", "PS3", "Pair", "", "1", "Yes", "Yes"),
            ("Beta", "PS3", "Pair", "", "1", "Yes", "No")] if repeated else [
            ("Collection", "PS3", "", "Alpha | Beta", "2", "Yes", "Yes")]
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(HEADINGS)
        writer.writerows(rows)
    return prepare_import(path)


def _setup(root, *, repeated=False, bound=True, standalone=False):
    path = root / "library.sqlite3"
    core = LibraryDatabase(path)
    core.initialize()
    PhysicalCollection(path).initialize()
    DigitalArchive(path).initialize()
    plan = _source(root / "packages.csv", repeated)
    decisions = ([ImportDecision(2, "create_game"), ImportDecision(3, "create_game")]
                 if repeated else [ImportDecision(2, "skip")])
    if standalone:
        draft = prepare_package_draft(plan.source_file)
        apply_approved_packages(draft, path, root / "import_backups",
                                confirmed=True, create_missing_games=True, development_mode=bound)
    else:
        execute_package_aware_import(plan, decisions, database_path=path,
                                     backup_directory=root / "import_backups",
                                     confirmed=True, approve_packages=True, development_mode=bound)
    source = next(g["id"] for g in core.list_games() if g["title"] == "Alpha")
    moving = core.list_versions(source)[0]["id"]
    retained = core.add_version(source, "PS2")
    destination = core.create_game("Corrected Alpha", "PS4")
    PhysicalCollection(path).set_copies(moving, "Sample Owner", 2)
    return path, plan, decisions, source, destination, moving, retained


def _preview(case, *, retained=False):
    path, _, _, source, destination, moving, replacement = case
    return preview_version_transfer(path, source, destination,
                                    replacement if retained else moving,
                                    replacement_preferred_version_id=None if retained else replacement)


def _execute(case, root):
    plan = _preview(case)
    assert plan.eligible_for_further_review, plan.as_text()
    assert len(plan.package_history) == 1
    assert "Fully bound packages affected" in plan.as_text()
    return execute_version_transfer(case[0], root / "transfer_backups", plan,
                                    confirmed=True, development_mode=True)


@pytest.mark.parametrize("mode", ["explicit", "repeated", "standalone"])
def test_bound_member_transfer_and_exact_package_reimport_are_safe(tmp_path, mode):
    case = _setup(tmp_path, repeated=mode == "repeated", standalone=mode == "standalone")
    path, plan, decisions, source, destination, moving, replacement = case
    source_bytes = Path(plan.source_file).read_bytes()
    tables = ["archive_packages", "archive_package_members", "gam_package_source_bindings",
              "physical_copies", "digital_records", "digital_events"]
    if mode != "standalone":
        tables.append("spreadsheet_import_rows")
    original = {t: _rows(path, t) for t in tables}
    original_backup = (tmp_path / "import_backups" / "master_library.pre_import.sqlite3").read_bytes()
    result = _execute(case, tmp_path)
    assert result.version_id == moving
    assert all(_rows(path, t) == saved for t, saved in original.items())
    assert all(_rows(Path(result.backup_path), t) == saved for t, saved in original.items())
    assert not packages_for_game(path, source)
    assert len(packages_for_game(path, destination)) == 1
    members = read_package_tree(path)[0]["children"]
    assert len(members) == 2
    assert next(m for m in members if m["version_id"] == moving)["game_id"] == destination
    snapshot = path.read_bytes()
    if mode == "standalone":
        repeat = apply_approved_packages(prepare_package_draft(plan.source_file), path,
                                         tmp_path / "import_backups", confirmed=True,
                                         development_mode=True)
        assert repeat.already_imported == 1 and repeat.backup_path is None
    else:
        repeat = execute_package_aware_import(plan, decisions, database_path=path,
                                             backup_directory=tmp_path / "import_backups",
                                             confirmed=True, approve_packages=True, development_mode=True)
        assert repeat.previously_imported_packages == 1 and repeat.games.backup_path is None
    assert path.read_bytes() == snapshot
    assert Path(plan.source_file).read_bytes() == source_bytes
    assert (tmp_path / "import_backups" / "master_library.pre_import.sqlite3").read_bytes() == original_backup


@pytest.mark.parametrize("retained", [False, True])
def test_legacy_package_remains_blocked(tmp_path, retained):
    case = _setup(tmp_path, bound=False)
    path = case[0]
    before = path.read_bytes()
    plan = _preview(case, retained=retained)
    assert "package_provenance" in {b.code for b in plan.blockers}
    with pytest.raises(ValueError, match="unresolved preflight blockers"):
        execute_version_transfer(path, tmp_path / "transfer_backups", plan,
                                 confirmed=True, development_mode=True)
    assert path.read_bytes() == before
    assert not (tmp_path / "transfer_backups").exists()


@pytest.mark.parametrize("tamper", ["sibling_status", "source_rows", "missing_member"])
def test_inconsistent_sibling_binding_blocks_whole_package(tmp_path, tamper):
    case = _setup(tmp_path)
    path, _, _, _, _, moving, _ = case
    with closing(sqlite3.connect(path)) as db, db:
        if tamper == "sibling_status":
            db.execute("UPDATE archive_package_members SET original_status='Changed' WHERE version_id<>?", (moving,))
        elif tamper == "source_rows":
            db.execute("UPDATE archive_packages SET source_rows_json='[999]'")
        else:
            db.execute("DELETE FROM archive_package_members WHERE version_id<>?", (moving,))
    before = path.read_bytes()
    plan = _preview(case)
    assert "package_provenance" in {b.code for b in plan.blockers}
    assert path.read_bytes() == before


def test_changed_source_package_only_label_cannot_auto_create_duplicate(tmp_path):
    case = _setup(tmp_path, standalone=True)
    path, _, _, source, destination, moving, _ = case
    _execute(case, tmp_path)
    incoming = tmp_path / "new.csv"
    incoming.write_text("Game Title,Preferred Platform,Downloaded / Archived\nAlpha,PS3,No\n", encoding="utf-8")
    plan = prepare_import(incoming)
    before = path.read_bytes()
    for decision in (ImportDecision(2, "create_game"), ImportDecision(2, "add_version", game_id=source)):
        with pytest.raises(ValueError, match="historical import evidence"):
            execute_approved_import(plan, [decision], database_path=path,
                                    backup_directory=tmp_path / "new_backups")
    assert path.read_bytes() == before
    draft = ImportExecutionDraft(plan, database_path=path, backup_directory=tmp_path / "new_backups")
    with pytest.raises(ValueError, match="Possible duplicate"):
        draft.create_new(2)
    draft.match_version(2, moving, confirm_title_mismatch=True)
    assert draft.execute(confirmed=True).matched_versions == 1
    assert moving in {v["id"] for v in LibraryDatabase(path).list_versions(destination)}


def test_native_disposable_transfer_preserves_bound_package(tmp_path, monkeypatch):
    case = _setup(tmp_path, repeated=True)
    path, _, _, source, destination, moving, replacement = case
    original = path.read_bytes()
    app = QApplication.instance() or QApplication([])
    editor = DisposableTitleEditorPanel(path)
    root = editor.service.database_path.parent
    try:
        editor.show()
        app.processEvents()
        assert editor.open_version_transfer()
        dialog = editor._transfer_dialog
        for combo, value in ((dialog.source, source), (dialog.version, moving),
                             (dialog.destination, destination), (dialog.replacement, replacement)):
            index = combo.findData(value)
            assert index >= 0
            combo.setCurrentIndex(index)
        assert dialog.review_transfer()
        assert "Fully bound packages affected" in dialog.details.toPlainText()
        assert dialog.execute_button.isEnabled()
        monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes)
        assert dialog.confirm_transfer()
        assert editor.change_report().change_count == 2
        assert _rows(editor.service.database_path, "archive_package_members") == _rows(path, "archive_package_members")
        assert _rows(editor.service.database_path, "gam_package_source_bindings") == _rows(path, "gam_package_source_bindings")
        assert path.read_bytes() == original
    finally:
        editor.close()
    assert not root.exists()
    assert path.read_bytes() == original
