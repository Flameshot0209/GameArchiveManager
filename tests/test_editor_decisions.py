"""Persistent decision and identity guards on disposable, publicly initialized libraries."""
from contextlib import closing
from pathlib import Path
import json
import sqlite3

import pytest

from game_archive_manager.library.database import LibraryDatabase
from game_archive_manager.library.editor_rename import LibraryTitleEditor
from game_archive_manager.library import editor_storage


@pytest.fixture
def library(tmp_path):
    path = tmp_path / 'synthetic.sqlite3'
    core = LibraryDatabase(path)
    core.initialize()
    left = core.create_game('Example Adventure', 'PS3')
    right = core.create_game('Different Adventure', 'PS3')
    editor = LibraryTitleEditor(path, tmp_path / 'backups', development_mode=True)
    return path, core, editor, left, right


def tables(path):
    with closing(sqlite3.connect(path)) as db:
        return {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def test_previews_and_context_do_not_initialize_extension(library):
    path, _, editor, left, right = library
    original = path.read_bytes()
    editor.preview_rename(left, 'Curated Adventure')
    editor.preview_alias(left, 'Alternate Name', platform='PS3')
    editor.preview_keep_separate(left, right)
    editor.preview_review_later((left, right), 'similar_title_review', 'evidence-v1')
    snapshot, aliases, separate, deferred = editor.recommendation_context()
    assert {game['id'] for game in snapshot} == {left, right}
    assert (aliases, separate, deferred) == ({}, (), ())
    assert path.read_bytes() == original
    assert not editor.backup_directory.exists()


@pytest.mark.parametrize('operation', ['rename', 'alias', 'separate', 'defer'])
def test_production_writes_are_disabled_by_default(library, operation):
    path, _, _, left, right = library
    editor = LibraryTitleEditor(path, path.parent / 'disabled-backups')
    before = path.read_bytes()
    with pytest.raises(PermissionError, match='development_mode'):
        if operation == 'rename':
            editor.rename_game(left, 'Curated', confirmed=True)
        elif operation == 'alias':
            editor.add_source_alias(left, 'Alternate', confirmed=True)
        elif operation == 'separate':
            editor.keep_separate(left, right, confirmed=True)
        else:
            editor.review_later((left, right), 'similar', 'evidence', confirmed=True)
    assert path.read_bytes() == before
    assert not editor.backup_directory.exists()


def test_separate_pair_survives_reopen_and_rename(library):
    path, core, editor, left, right = library
    versions = {gid: core.list_versions(gid) for gid in (left, right)}
    preview = editor.preview_keep_separate(right, left, reason='Distinct releases')
    result = editor.keep_separate(right, left, reason='Distinct releases',
                                  confirmed=True, expected_state=preview.state_token)
    assert result.changed and Path(result.backup_path).exists()
    editor.rename_game(left, 'Curated Adventure', confirmed=True)
    reopened = LibraryTitleEditor(path, editor.backup_directory)
    assert reopened.separate_pairs() == (tuple(sorted((left, right))),)
    assert {gid: core.list_versions(gid) for gid in (left, right)} == versions
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('PRAGMA user_version').fetchone() == (1,)
        assert db.execute('PRAGMA foreign_key_check').fetchall() == []
        assert db.execute('SELECT operation FROM gam_editor_audit ORDER BY rowid').fetchall() == [
            ('keep_separate',), ('rename',)]


def test_separate_repeat_is_idempotent_without_rotating_backup(library):
    path, _, editor, left, right = library
    editor.keep_separate(left, right, confirmed=True)
    before, backup = path.read_bytes(), editor.backup_path.read_bytes()
    assert not editor.keep_separate(right, left, confirmed=True).changed
    assert path.read_bytes() == before
    assert editor.backup_path.read_bytes() == backup


def test_existing_same_title_noop_is_safe(library):
    _, core, editor, left, _ = library
    core.create_game('Example Adventure', 'PS2')
    assert not editor.rename_game(left, 'Example Adventure', confirmed=True).changed
    assert not editor.backup_directory.exists()


def test_confirmed_separate_pair_does_not_authorize_other_collisions(library):
    _, core, editor, left, right = library
    editor.keep_separate(left, right, confirmed=True)
    assert editor.rename_game(left, 'Different Adventure', remember_old_title=False, confirmed=True).changed
    assert len(core.list_games()) == 2
    third = core.create_game('Different Adventure', 'PS2')
    with pytest.raises(ValueError, match='different game'):
        editor.rename_game(third, 'Different Adventure (PS2 version)', confirmed=True)


def test_shared_console_qualifier_collision_is_rejected(library):
    _, _, editor, left, right = library
    with pytest.raises(ValueError, match='different game'):
        editor.rename_game(right, 'Example Adventure (PS3 version)', confirmed=True)
    assert not editor.backup_directory.exists()
    assert editor.match_source_title('Example Adventure (PS3 version)', 'PS3') == left


def test_exact_raw_match_is_retained_with_different_actual_console(library):
    _, core, editor, _, _ = library
    identifier = core.create_game('Console Label (PS3 version)', 'PS2')
    assert editor.match_source_title('Console Label (PS3 version)', 'PS3') == identifier


@pytest.mark.parametrize('title', ['Example Adventure 2', 'Example Adventure Remake',
                                   'Example Adventure Definitive Edition'])
def test_meaningful_title_distinctions_remain_renameable(library, title):
    _, core, editor, _, right = library
    assert editor.rename_game(right, title, confirmed=True).changed
    assert len(core.list_games()) == 2


def test_deferred_evidence_persists_and_changed_evidence_is_distinct(library):
    path, _, editor, left, right = library
    preview = editor.preview_review_later((left, right), 'similar_title_review',
                                         'signature-one', reason='Research editions')
    result = editor.review_later((left, right), 'similar_title_review', 'signature-one',
                                reason='Research editions', confirmed=True, expected_state=preview.state_token)
    assert result.changed
    reopened = LibraryTitleEditor(path, editor.backup_directory)
    record, = reopened.deferred()
    assert record.game_ids == tuple(sorted((left, right)))
    assert (record.kind, record.evidence_signature, record.reason) == (
        'similar_title_review', 'signature-one', 'Research editions')
    assert record.created_at and record.decision_id
    evidence = json.loads(record.evidence_json)
    assert evidence['game_ids'] == list(record.game_ids)
    assert {game['title'] for game in evidence['games']} == {'Example Adventure', 'Different Adventure'}
    assert all(version['id'] for game in evidence['games'] for version in game['versions'])
    assert not editor.review_later((right, left), 'similar_title_review', 'signature-one', confirmed=True).changed
    assert editor.preview_review_later((left, right), 'similar_title_review', 'signature-two').change_needed
    assert editor.review_later((left, right), 'similar_title_review', 'signature-two', confirmed=True).changed
    assert len(reopened.deferred()) == 2


@pytest.mark.parametrize('action', ['separate', 'defer'])
def test_persistent_decisions_require_confirmation(library, action):
    path, _, editor, left, right = library
    before = path.read_bytes()
    with pytest.raises(PermissionError):
        if action == 'separate':
            editor.keep_separate(left, right)
        else:
            editor.review_later((left, right), 'similar', 'signature')
    assert path.read_bytes() == before
    assert not editor.backup_directory.exists()


def test_invalid_subject_ids_are_rejected_without_metadata(library):
    path, _, editor, left, right = library
    for subject in [(left, left), (left, 'unknown')]:
        with pytest.raises(ValueError):
            editor.keep_separate(*subject, confirmed=True)
    for subjects in [(), (left, left), (left, 'unknown'), left]:
        with pytest.raises(ValueError):
            editor.review_later(subjects, 'similar', 'signature', confirmed=True)
    assert not set(editor_storage.TABLE_SQL) & tables(path)


@pytest.mark.parametrize('action', ['separate', 'defer', 'alias'])
def test_stale_preview_cannot_write_decision_or_alias(library, action):
    path, core, editor, left, right = library
    if action == 'separate':
        preview = editor.preview_keep_separate(left, right)
    elif action == 'defer':
        preview = editor.preview_review_later((left, right), 'similar', 'signature')
    else:
        preview = editor.preview_alias(left, 'Alternate')
    core.create_game('Concurrent Addition', 'PS2')
    before = path.read_bytes()
    with pytest.raises(ValueError, match='changed since confirmation'):
        if action == 'separate':
            editor.keep_separate(left, right, confirmed=True, expected_state=preview.state_token)
        elif action == 'defer':
            editor.review_later((left, right), 'similar', 'signature', confirmed=True,
                                expected_state=preview.state_token)
        else:
            editor.add_source_alias(left, 'Alternate', confirmed=True, expected_state=preview.state_token)
    assert path.read_bytes() == before
    assert not editor.backup_directory.exists()


def test_partial_extension_is_refused_without_migration(library):
    path, _, editor, left, _ = library
    with closing(sqlite3.connect(path)) as db:
        db.execute(editor_storage.TABLE_SQL['gam_editor_meta'])
        db.commit()
    before = path.read_bytes()
    with pytest.raises(ValueError, match='Incomplete editor extension'):
        editor.rename_game(left, 'Curated', confirmed=True)
    assert path.read_bytes() == before


@pytest.mark.parametrize('change', ["owner='some-other-application'", 'version=2'])
def test_foreign_or_newer_extension_is_refused(library, change):
    path, _, editor, left, right = library
    editor.keep_separate(left, right, confirmed=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute('UPDATE gam_editor_meta SET ' + change)
        db.commit()
    before, backup = path.read_bytes(), editor.backup_path.read_bytes()
    with pytest.raises(ValueError, match='ownership/version'):
        editor.rename_game(left, 'Curated', confirmed=True)
    assert path.read_bytes() == before
    assert editor.backup_path.read_bytes() == backup


def test_deferred_subject_constraints_are_verified_on_reopen(library):
    path, _, editor, left, right = library
    editor.review_later((left, right), 'similar', 'signature', confirmed=True)
    with closing(sqlite3.connect(path)) as db:
        db.execute('UPDATE gam_editor_deferred SET subjects_key=?', ('["incorrect"]',))
        db.commit()
    before = path.read_bytes()
    with pytest.raises(ValueError, match='subjects differ'):
        editor.deferred()
    assert path.read_bytes() == before


def test_pre_edit_backup_contains_committed_wal_state(library):
    path, core, editor, left, _ = library
    with closing(sqlite3.connect(path)) as keeper:
        assert keeper.execute('PRAGMA journal_mode=WAL').fetchone() == ('wal',)
        extra = core.create_game('Committed Before Edit', 'PS2')
        editor.rename_game(left, 'Curated Adventure', confirmed=True)
        with closing(sqlite3.connect(editor.backup_path)) as snapshot:
            assert snapshot.execute('PRAGMA integrity_check').fetchone() == ('ok',)
            assert snapshot.execute('SELECT title FROM games WHERE id=?', (left,)).fetchone() == ('Example Adventure',)
            assert snapshot.execute('SELECT title FROM games WHERE id=?', (extra,)).fetchone() == ('Committed Before Edit',)
            assert snapshot.execute('PRAGMA foreign_key_check').fetchall() == []


def test_deferred_original_evidence_remains_inspectable_after_rename(library):
    _, _, editor, left, right = library
    editor.review_later((left, right), 'similar', 'first-evidence', reason='Compare consoles', confirmed=True)
    original, = editor.deferred()
    editor.rename_game(left, 'Later Curated Name', confirmed=True)
    stored, = editor.deferred()
    assert stored.evidence_json == original.evidence_json
    assert 'Example Adventure' in stored.evidence_json
    assert 'Later Curated Name' not in stored.evidence_json


@pytest.mark.parametrize('title', ['(PS3)', '(PS3 version)', '  ( ps3  VERSION ) '])
def test_qualifier_only_rename_is_rejected_before_backup(library, title):
    path, _, editor, left, _ = library
    before = path.read_bytes()
    with pytest.raises(ValueError, match='logical game name'):
        editor.preview_rename(left, title)
    with pytest.raises(ValueError, match='logical game name'):
        editor.rename_game(left, title, confirmed=True)
    assert path.read_bytes() == before
    assert not editor.backup_directory.exists()


@pytest.mark.parametrize(('title', 'scope'), [
    ('(PS3 version)', ''), ('(PS3)', 'PS3'), ('(PS2 version)', 'PS2'),
])
def test_qualifier_only_alias_is_rejected_in_its_trusted_console_context(library, title, scope):
    path, _, editor, left, _ = library
    before = path.read_bytes()
    with pytest.raises(ValueError, match='logical game name'):
        editor.preview_alias(left, title, platform=scope)
    with pytest.raises(ValueError, match='logical game name'):
        editor.add_source_alias(left, title, platform=scope, confirmed=True)
    assert path.read_bytes() == before
    assert not editor.backup_directory.exists()


def test_existing_qualifier_only_name_remains_a_harmless_noop(library):
    path, _, editor, left, _ = library
    with closing(sqlite3.connect(path)) as db:
        db.execute('UPDATE games SET title=? WHERE id=?', ('(PS3 version)', left))
        db.commit()
    before = path.read_bytes()
    assert not editor.preview_rename(left, '(PS3 version)').change_needed
    assert not editor.rename_game(left, '(PS3 version)', confirmed=True).changed
    assert path.read_bytes() == before
    assert not editor.backup_directory.exists()


def test_unmatched_console_qualifier_is_not_removed_as_identity(library):
    _, _, editor, left, right = library
    # Both games actually have PS3 versions, so a PS2-only label is not stripped.
    assert editor.rename_game(left, '(PS2 version)', confirmed=True).changed
    assert editor.add_source_alias(right, '(Wii version)', platform='PS3', confirmed=True).changed


def test_global_qualified_alias_collision_uses_all_owner_console_versions(library):
    _, core, editor, left, right = library
    core.add_version(left, 'PS2')
    editor.rename_game(left, 'Former Name (PS2 version)', confirmed=True)
    editor.rename_game(left, 'Curated Name', confirmed=True)
    assert editor.match_source_title('Former Name', 'PS3') == left
    with pytest.raises(ValueError, match='another game'):
        editor.preview_alias(right, 'Former Name', platform='PS3')
    with pytest.raises(ValueError, match='another game'):
        editor.add_source_alias(right, 'Former Name', platform='PS3', confirmed=True)
