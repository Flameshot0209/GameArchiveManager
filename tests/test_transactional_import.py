"""Transactional importer acceptance tests; all use temporary libraries."""
import csv
from contextlib import closing
from hashlib import sha256
from dataclasses import replace
from pathlib import Path
import sqlite3

import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.digital import DigitalArchive
from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.physical import PhysicalCollection
from game_archive_manager.library.pre_import_backup import PreImportBackup
from game_archive_manager.library.transactional_import import (
    ImportDecision, execute_approved_import,
)


def source(tmp_path, rows=None):
    path = tmp_path / 'source.csv'
    rows = rows if rows is not None else [['No', 'First Game', 'PS2', 'Verified', '', 'Vimm Label']]
    with path.open('w', encoding='utf-8', newline='') as stream:
        writer = csv.writer(stream)
        writer.writerow(['Downloaded / Archived', 'Game Title', 'Preferred Platform',
                         'Size Confidence', 'Linked Record', "Vimm's Search"])
        writer.writerows(rows)
    return path


@pytest.fixture
def env(tmp_path):
    path = tmp_path / 'library.sqlite3'
    library = LibraryDatabase(path)
    library.initialize()
    digital = DigitalArchive(path)
    digital.initialize()
    physical = PhysicalCollection(path)
    physical.initialize()
    return tmp_path, path, library, digital, physical


def perform(env, src, decisions=None, *, plan=None):
    folder, db, *_ = env
    plan = plan or prepare_import(src)
    if decisions is None:
        decisions = [ImportDecision(row.source_row, 'create_game') for row in plan.rows]
    return execute_approved_import(plan, decisions, database_path=db,
                                   backup_directory=folder / 'backup')


def get_imports(path):
    with closing(sqlite3.connect(path)) as db:
        return db.execute('SELECT COUNT(*) FROM spreadsheet_import_rows').fetchone()[0]


def test_new_pending_game_creates_one_game_and_no_verification(env):
    folder, db, library, digital, _ = env
    result = perform(env, source(folder))
    assert result.created_games == 1 and result.marked_imported_verified == 0
    game = library.list_games()[0]
    assert game['preferred_platform'] == 'PS2'
    assert digital.get_record(library.list_versions(game['id'])[0]['id']) is None
    assert PreImportBackup(db, folder / 'backup').inspect_backup() == (1, (0, 0))


def test_imported_verified_uses_import_origin_without_fabricating_metadata(env):
    folder, db, library, digital, _ = env
    result = perform(env, source(folder, [['Yes', 'Archived Game', 'PSP', 'Verified', '', '']]))
    assert result.marked_imported_verified == 1
    game_id = library.list_games()[0]['id']
    record = digital.get_record(library.list_versions(game_id)[0]['id'])
    assert record['origin'] == 'imported'
    assert record['file_path'] is None and record['size_bytes'] is None
    assert record['sha256'] is None and record['verified_at'] is None


def test_size_confidence_verified_is_not_archived(env):
    folder, db, library, digital, _ = env
    perform(env, source(folder, [['No', 'Game', 'PS2', 'Verified', '', '']]))
    vid = library.list_versions(library.list_games()[0]['id'])[0]['id']
    assert digital.get_record(vid) is None


def test_use_version_preserves_application_verification_and_physical_copies(env):
    folder, db, library, digital, physical = env
    game_id = library.create_game('Existing', 'PS2')
    version_id = library.list_versions(game_id)[0]['id']
    physical.set_copies(version_id, 'Papi', 2)
    file = folder / 'complete.iso'
    file.write_bytes(b'actual content')
    verified = digital.verify_file(version_id, file)
    result = perform(env, source(folder, [['No', 'Existing', 'PS2', '', '', '']]),
                     [ImportDecision(2, 'use_version', version_id=version_id)])
    assert result.matched_versions == 1 and result.marked_imported_verified == 0
    assert digital.get_record(version_id) == verified
    assert physical.total_copies(version_id) == 2
    assert len(library.list_games()) == 1


def test_yes_does_not_override_application_verification(env):
    folder, db, library, digital, _ = env
    game_id = library.create_game('Existing', 'PS2')
    vid = library.list_versions(game_id)[0]['id']
    file = folder / 'complete.iso'; file.write_bytes(b'file data')
    before = digital.verify_file(vid, file)
    result = perform(env, source(folder, [['Yes', 'Existing', 'PS2', '', '', '']]),
                     [ImportDecision(2, 'use_version', version_id=vid)])
    assert result.marked_imported_verified == 0
    assert digital.get_record(vid) == before
    assert len(digital.history(vid)) == 1


def test_add_version_does_not_change_preferred(env):
    folder, db, library, _, _ = env
    gid = library.create_game('Existing', 'PS2')
    result = perform(env, source(folder, [['No', 'Existing', 'GameCube', '', '', '']]),
                     [ImportDecision(2, 'add_version', game_id=gid)])
    assert result.added_versions == 1
    assert library.list_games()[0]['preferred_platform'] == 'PS2'
    assert len(library.list_versions(gid)) == 2


def test_similar_title_other_platform_is_not_automatically_merged(env):
    folder, db, library, _, _ = env
    original = library.create_game('Existing', 'PS2')
    result = perform(env, source(folder, [['No', 'Existing', 'PSP', '', '', '']]))
    assert result.created_games == 1
    assert len(library.list_games()) == 2
    assert library.list_games()[0]['id'] != library.list_games()[1]['id']


def test_duplicate_game_platform_requires_explicit_override(env):
    folder, db, library, _, _ = env
    library.create_game('Existing', 'PS2')
    with pytest.raises(ValueError, match='existing title/platform'):
        perform(env, source(folder, [['No', 'Existing', 'PS2', '', '', '']]))
    assert len(library.list_games()) == 1
    assert not (folder / 'backup' / 'master_library.pre_import.sqlite3').exists()


def test_explicit_duplicate_can_be_created_separately(env):
    folder, db, library, _, _ = env
    library.create_game('Existing', 'PS2')
    perform(env, source(folder, [['No', 'Existing', 'PS2', '', '', '']]),
            [ImportDecision(2, 'create_game', allow_duplicate=True)])
    assert len(library.list_games()) == 2


def test_repeat_import_is_idempotent_and_does_not_rotate_backup(env):
    folder, db, library, _, _ = env
    csv_file = source(folder)
    first = perform(env, csv_file)
    snapshot = Path(first.backup_path).read_bytes()
    second = perform(env, csv_file)
    assert second.already_imported == 1 and second.backup_path is None
    assert len(library.list_games()) == 1
    assert get_imports(db) == 1
    assert Path(first.backup_path).read_bytes() == snapshot


def test_changed_existing_import_decision_rejected(env):
    folder, db, library, _, _ = env
    csv_file = source(folder)
    perform(env, csv_file)
    with pytest.raises(ValueError, match='previously imported differently'):
        execute_approved_import(
            prepare_import(csv_file),
            [ImportDecision(2, 'use_version', version_id=library.list_versions(library.list_games()[0]['id'])[0]['id'])],
            database_path=db, backup_directory=folder / 'backup',
        )
    assert len(library.list_games()) == 1


def test_changed_source_after_approval_rejected_without_backup(env):
    folder, db, library, _, _ = env
    csv_file = source(folder)
    plan = prepare_import(csv_file)
    csv_file.write_text(csv_file.read_text() + '\n', encoding='utf-8')
    with pytest.raises(ValueError, match='changed'):
        perform(env, csv_file, plan=plan)
    assert not (folder/'backup'/'master_library.pre_import.sqlite3').exists()
    assert library.list_games() == []


def test_every_row_requires_approval(env):
    folder, db, library, _, _ = env
    csv_file = source(folder, [['No','A','PS2','','',''], ['No','B','PS2','','','']])
    with pytest.raises(ValueError, match='Every source row'):
        perform(env, csv_file, [ImportDecision(2, 'create_game')])
    assert library.list_games() == []


def test_unknown_status_is_rejected_without_claiming_verified(env):
    folder, db, library, _, _ = env
    csv_file = source(folder, [['Maybe','A','PS2','','','']])
    with pytest.raises(ValueError, match='unknown archive status'):
        perform(env, csv_file)
    assert library.list_games() == []


def test_unknown_status_can_be_explicitly_skipped(env):
    folder, db, library, _, _ = env
    csv_file = source(folder, [['Maybe','A','PS2','','','']])
    result = perform(env, csv_file, [ImportDecision(2,'skip')])
    assert result.skipped == 1 and result.backup_path is None
    assert library.list_games() == []


def test_compilation_is_not_silently_a_single_game(env):
    folder, db, library, _, _ = env
    csv_file = source(folder, [['No', 'Game A; Game B', 'PS3', '', '', '']])
    with pytest.raises(ValueError, match='multi-game mapping'):
        perform(env, csv_file)
    assert library.list_games() == []


def test_compilation_can_be_skipped_and_other_game_imported(env):
    folder, db, library, _, _ = env
    csv_file = source(folder, [['No','Game A; Game B','PS3','','',''], ['No','Normal Game','PS2','','','']])
    result = perform(env, csv_file, [ImportDecision(2,'skip'), ImportDecision(3,'create_game')])
    assert result.created_games == 1 and result.skipped == 1
    assert library.list_games()[0]['title'] == 'Normal Game'


def test_source_csv_is_unchanged(env):
    folder, db, library, _, _ = env
    csv_file = source(folder)
    digest = sha256(csv_file.read_bytes()).hexdigest()
    perform(env, csv_file)
    assert sha256(csv_file.read_bytes()).hexdigest() == digest


def test_failed_database_write_rolls_back_all_games_and_event_history(env):
    folder, db, library, digital, _ = env
    csv_file = source(folder, [['No','First','PS2','','',''], ['Yes','Second','PSP','','','']])
    # Force a failure after the first game was inserted into this very transaction.
    with closing(sqlite3.connect(db)) as c:
        c.execute('''CREATE TRIGGER block_import AFTER INSERT ON digital_events
                     BEGIN SELECT RAISE(ABORT, 'forced failure'); END''')
        c.commit()
    with pytest.raises(sqlite3.DatabaseError, match='forced failure'):
        perform(env, csv_file)
    assert library.list_games() == []
    assert digital.list_verified() == []
    with closing(sqlite3.connect(db)) as c:
        assert c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='spreadsheet_import_rows'").fetchone() is None
    assert PreImportBackup(db, folder / 'backup').inspect_backup() == (1, (0, 0))


def test_backup_contains_exact_state_before_successful_import(env):
    folder, db, library, _, physical = env
    gid = library.create_game('Old', 'PS1')
    vid = library.list_versions(gid)[0]['id']
    physical.set_copies(vid, 'Me', 2)
    result = perform(env, source(folder, [['No', 'New', 'PS2', '', '', '']]))
    with closing(sqlite3.connect(result.backup_path)) as c:
        assert c.execute('SELECT COUNT(*) FROM games').fetchone()[0] == 1
        assert c.execute('SELECT SUM(quantity) FROM physical_copies').fetchone()[0] == 2
        assert c.execute("SELECT name FROM sqlite_master WHERE name='spreadsheet_import_rows'").fetchone() is None
    assert len(library.list_games()) == 2


def test_missing_digital_tables_rejected_before_backup(tmp_path):
    db = tmp_path/'library.sqlite3'
    LibraryDatabase(db).initialize()
    csv_file = source(tmp_path)
    with pytest.raises(RuntimeError, match='digital_records'):
        execute_approved_import(prepare_import(csv_file), [ImportDecision(2,'create_game')],
                                database_path=db, backup_directory=tmp_path/'backup')
    assert not (tmp_path/'backup'/'master_library.pre_import.sqlite3').exists()


def test_unknown_target_rejected_without_backup(env):
    folder, db, library, _, _ = env
    csv_file = source(folder)
    with pytest.raises(ValueError, match='missing or different-console'):
        perform(env, csv_file, [ImportDecision(2,'use_version',version_id='missing')])
    assert not (folder/'backup'/'master_library.pre_import.sqlite3').exists()


def test_skip_all_does_not_rotate_backup(env):
    folder, db, library, _, _ = env
    csv_file = source(folder)
    result = perform(env, csv_file, [ImportDecision(2,'skip')])
    assert result.skipped == 1 and result.backup_path is None
    assert list((folder/'backup').glob('*')) == [] if (folder/'backup').exists() else True


def test_provenance_keeps_original_package_and_search_metadata(env):
    folder, db, library, _, _ = env
    csv_file = source(folder, [['No', 'Normal Game', 'PS2', 'Estimated', 'PKG-42', 'Search Alias']])
    perform(env, csv_file)
    with closing(sqlite3.connect(db)) as c:
        record = c.execute('''SELECT linked_record,vimms_search,size_confidence,original_status,
                              raw_cells_json FROM spreadsheet_import_rows''').fetchone()
    assert record[:4] == ('PKG-42', 'Search Alias', 'Estimated', 'No')
    assert 'Normal Game' in record[4]


def test_no_conflicting_reimport_preserves_older_verified_status(env):
    folder, db, library, digital, _ = env
    gid = library.create_game('Existing', 'PS2')
    vid = library.list_versions(gid)[0]['id']
    digital.mark_imported_verified(vid)
    perform(env, source(folder, [['No', 'Existing', 'PS2', '', '', '']]),
            [ImportDecision(2,'use_version',version_id=vid)])
    assert digital.get_record(vid)['origin'] == 'imported'


def test_tampered_warnings_cannot_approve_multi_game_package(env):
    folder, db, library, _, _ = env
    path = source(folder, [['No', 'A; B', 'PS2', '', '', '']])
    plan = prepare_import(path)
    sneaky_row = replace(plan.rows[0], warnings=(), resolution='proposed_new')
    sneaky_plan = replace(plan, rows=(sneaky_row,))
    with pytest.raises(ValueError, match='multi-game mapping'):
        perform(env, path, plan=sneaky_plan)
    assert library.list_games() == []


def test_multiple_new_games_in_one_source_must_not_duplicate_same_title_platform(env):
    folder, db, library, _, _ = env
    path = source(folder, [['No', 'A', 'PS2', '', '', ''], ['No', 'A', 'PS2', '', '', '']])
    with pytest.raises(ValueError, match='existing title/platform'):
        perform(env, path)
    assert library.list_games() == []


def test_reimport_approved_verified_adds_only_one_audit_event(env):
    folder, db, library, digital, _ = env
    path = source(folder, [['Yes', 'A', 'PS2', '', '', '']])
    perform(env, path)
    perform(env, path)
    vid = library.list_versions(library.list_games()[0]['id'])[0]['id']
    assert len(digital.history(vid)) == 1


def test_second_approved_import_rotates_single_backup_to_last_preimport_state(env):
    folder, db, library, _, _ = env
    path = source(folder, [['No', 'First', 'PS2', '', '', '']])
    result1 = perform(env, path)
    path.write_text('Downloaded / Archived,Game Title,Preferred Platform,Size Confidence,Linked Record,Vimm\'s Search\nNo,Second,PS2,,,\n', encoding='utf-8')
    result2 = perform(env, path)
    assert result1.backup_path == result2.backup_path
    assert len(library.list_games()) == 2
    with closing(sqlite3.connect(result2.backup_path)) as c:
        assert c.execute('SELECT title FROM games').fetchall() == [('First',)]
    assert sorted(p.name for p in (folder/'backup').iterdir()) == ['master_library.pre_import.sqlite3']
