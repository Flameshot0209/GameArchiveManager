"""Integration tests for the human decision bridge. All writes stay in tmp_path."""
import csv
from dataclasses import replace

import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.import_review_model import ImportReviewSession
from game_archive_manager.library.import_execution import ImportExecutionDraft


@pytest.fixture
def lab(tmp_path):
    path = tmp_path / "library.sqlite3"
    lib = LibraryDatabase(path)
    lib.initialize()
    digital = DigitalArchive(path)
    digital.initialize()
    PhysicalCollection(path).initialize()
    src = tmp_path / "games.csv"

    def source(rows):
        with src.open("w", encoding="utf-8", newline="") as f:
            out = csv.writer(f)
            out.writerow(["Game Title", "Preferred Platform", "Downloaded / Archived"])
            out.writerows(rows)
        return prepare_import(src)

    def draft(plan, preview=None):
        return ImportExecutionDraft(plan, database_path=path,
                                    backup_directory=tmp_path / "backups", preview=preview)

    return lib, digital, src, source, draft, tmp_path


def test_blank_database_import_only_with_confirmation(lab):
    lib, dig, _, source, draft, base = lab
    d = draft(source([["My Game", "PS2", "Yes"]]))
    assert d.summary().unresolved == 1
    d.create_new(2)
    assert lib.list_games() == []
    assert not (base / "backups").exists()
    with pytest.raises(PermissionError):
        d.execute()
    assert lib.list_games() == []
    result = d.execute(confirmed=True)
    assert result.created_games == 1 and result.marked_imported_verified == 1
    assert len(lib.list_games()) == 1
    with pytest.raises(RuntimeError):
        d.execute(confirmed=True)


def test_preview_approved_and_skipped_choices_carry_over(lab):
    lib, dig, _, source, draft, _ = lab
    plan = source([["New", "PS2", "No"], ["Skip Me", "PSP", "No"]])
    preview = ImportReviewSession(plan)
    preview.approve_new(2)
    preview.skip(3)
    d = draft(plan, preview)
    assert d.summary().create == 1 and d.summary().skipped == 1
    assert d.summary().ready
    result = d.execute(confirmed=True)
    assert result.created_games == 1 and result.skipped == 1


def test_matching_existing_version_preserves_identity(lab):
    lib, dig, _, source, draft, _ = lab
    gid = lib.create_game("Existing", "PS2")
    vid = lib.list_versions(gid)[0]["id"]
    d = draft(source([["Existing", "PS2", "Yes"]]))
    with pytest.raises(ValueError):
        d.create_new(2)
    d.match_version(2, vid)
    result = d.execute(confirmed=True)
    assert result.matched_versions == 1 and result.marked_imported_verified == 1
    assert len(lib.list_games()) == 1
    assert dig.get_record(vid)["origin"] == "imported"


def test_attach_new_console_preserves_preferred(lab):
    lib, _, _, source, draft, _ = lab
    gid = lib.create_game("Existing", "PS2")
    d = draft(source([["Existing", "GameCube", "No"]]))
    d.attach_version(2, gid)
    result = d.execute(confirmed=True)
    assert result.added_versions == 1
    assert len(lib.list_versions(gid)) == 2
    assert lib.list_games()[0]["preferred_platform"] == "PS2"


def test_cannot_attach_existing_console_unless_explicit(lab):
    lib, _, _, source, draft, _ = lab
    gid = lib.create_game("Existing", "PS2")
    d = draft(source([["Existing", "PS2", "No"]]))
    with pytest.raises(ValueError):
        d.attach_version(2, gid)
    d.attach_version(2, gid, allow_duplicate_platform=True)
    assert d.decision_for(2).allow_duplicate


def test_title_mismatch_needs_additional_confirmation(lab):
    lib, _, _, source, draft, _ = lab
    gid = lib.create_game("Official Name", "PS2")
    vid = lib.list_versions(gid)[0]["id"]
    d = draft(source([["Slightly Different Name", "PS2", "No"]]))
    with pytest.raises(PermissionError):
        d.match_version(2, vid)
    with pytest.raises(PermissionError):
        d.attach_version(2, gid)
    d.match_version(2, vid, confirm_title_mismatch=True)
    assert d.decision_for(2).version_id == vid


def test_wrong_platform_blocked(lab):
    lib, _, _, source, draft, _ = lab
    gid = lib.create_game("Existing", "PS2")
    vid = lib.list_versions(gid)[0]["id"]
    d = draft(source([["Existing", "PSP", "No"]]))
    with pytest.raises(ValueError):
        d.match_version(2, vid)


def test_unknown_target_ids_blocked(lab):
    _, _, _, source, draft, _ = lab
    d = draft(source([["Test", "PS2", "No"]]))
    with pytest.raises(ValueError):
        d.match_version(2, "missing")
    with pytest.raises(ValueError):
        d.attach_version(2, "missing")


def test_duplicate_record_requires_separate_confirmation(lab):
    lib, _, _, source, draft, _ = lab
    lib.create_game("Same", "PS2")
    d = draft(source([["Same", "PS2", "No"]]))
    with pytest.raises(PermissionError):
        d.create_separate(2)
    d.create_separate(2, confirm_separate=True)
    result = d.execute(confirmed=True)
    assert result.created_games == 1 and len(lib.list_games()) == 2


def test_no_meaningless_explicit_duplicate(lab):
    _, _, _, source, draft, _ = lab
    d = draft(source([["Unique", "PS2", "No"]]))
    with pytest.raises(ValueError):
        d.create_separate(2, confirm_separate=True)


def test_flagged_multi_game_package_cannot_be_manually_approved(lab):
    _, _, _, source, draft, _ = lab
    d = draft(source([["Game 1; Game 2", "PS2", "No"]]))
    with pytest.raises(ValueError):
        d.match_version(2, "unknown")
    with pytest.raises(ValueError):
        d.create_separate(2, confirm_separate=True)
    d.skip(2)
    result = d.execute(confirmed=True)
    assert result.skipped == 1 and result.backup_path is None


def test_unknown_archive_status_must_be_skipped(lab):
    _, _, _, source, draft, _ = lab
    d = draft(source([["Mystery", "PSP", "Not Sure"]]))
    with pytest.raises(ValueError):
        d.create_new(2)
    d.skip(2)
    assert d.summary().ready


def test_no_execution_with_unreviewed_rows(lab):
    lib, _, _, source, draft, _ = lab
    d = draft(source([["A", "PSP", "No"], ["B", "PS2", "Yes"]]))
    d.create_new(2)
    with pytest.raises(ValueError):
        d.execute(confirmed=True)
    assert lib.list_games() == []


def test_mismatched_preview_is_rejected(lab):
    _, _, _, source, draft, _ = lab
    plan = source([["One", "PS2", "No"]])
    other = source([["Two", "PS2", "No"]])
    with pytest.raises(ValueError):
        draft(plan, ImportReviewSession(other))


def test_rows_not_changed_when_reset(lab):
    _, _, _, source, draft, _ = lab
    d = draft(source([["One", "PS2", "No"]]))
    d.skip(2)
    d.reset(2)
    assert d.decision_for(2) is None
    assert d.summary().unresolved == 1


def test_source_changed_between_approval_and_execution_fails(lab):
    lib, _, src, source, draft, base = lab
    d = draft(source([["One", "PS2", "No"]]))
    d.create_new(2)
    src.write_text("Game Title,Preferred Platform,Downloaded / Archived\nDifferent,PS2,No\n", encoding="utf8")
    with pytest.raises(ValueError):
        d.execute(confirmed=True)
    assert lib.list_games() == []
    assert not (base / "backups").exists()


def test_existing_games_snapshot_is_read_only(lab):
    lib, _, _, source, draft, _ = lab
    lib.create_game("One", "PSP")
    d = draft(source([["Two", "PS2", "No"]]))
    g = d.existing_games[0]
    assert g["title"] == "One"
    g["title"] = "changed locally"
    assert d.existing_games[0]["title"] == "One"
    assert lib.list_games()[0]["title"] == "One"


def test_preapproved_new_is_rejected_when_duplicate_is_present(lab):
    lib, _, _, source, draft, _ = lab
    plan = source([["Same", "PS2", "No"]])
    preview = ImportReviewSession(plan)
    preview.approve_new(2)
    lib.create_game("Same", "PS2")
    with pytest.raises(ValueError):
        draft(plan, preview)


def test_explicit_choice_of_wrong_row_is_rejected(lab):
    _, _, _, source, draft, _ = lab
    d = draft(source([["One", "PS2", "No"]]))
    with pytest.raises(ValueError):
        d.skip(999)
    with pytest.raises(ValueError):
        d.decision_for(999)


def test_review_operations_create_no_backup(lab):
    lib, _, _, source, draft, base = lab
    d = draft(source([["One", "PS2", "No"]]))
    d.create_new(2)
    d.summary(); d.decisions()
    assert not (base / "backups").exists()
    assert lib.list_games() == []


def test_exact_reimport_can_reuse_previous_decision_without_rotating_backup(lab):
    lib, _, _, source, draft, base = lab
    plan = source([["One", "PS2", "Yes"]])
    first = draft(plan)
    first.create_new(2)
    first.execute(confirmed=True)
    first_backup = (base / "backups")
    assert first_backup.exists()
    second = draft(plan)
    with pytest.raises(ValueError):
        second.create_new(2)
    second.reuse_previous_import(2)
    result = second.execute(confirmed=True)
    assert result.already_imported == 1
    assert result.backup_path is None
    assert len(lib.list_games()) == 1


def test_unknown_previous_import_cannot_be_reused(lab):
    _, _, _, source, draft, _ = lab
    d = draft(source([["One", "PS2", "No"]]))
    with pytest.raises(ValueError):
        d.reuse_previous_import(2)

def test_bulk_repeat_exact_source_is_validated_noop(lab):
    lib, _, _, source, draft, base = lab
    plan = source([["One", "PS2", "Yes"], ["Two", "PSP", "No"]])
    first = draft(plan)
    first.create_new(2)
    first.create_new(3)
    first.execute(confirmed=True)
    second = draft(plan)
    assert second.reuse_previous_imports() == frozenset({2, 3})
    assert second.summary().ready
    result = second.execute(confirmed=True)
    assert result.already_imported == 2
    assert result.backup_path is None
    assert len(lib.list_games()) == 2
