"""Regression: unified Auto Review must respect manually blocked console groups.

These tests exercise the same pure eligibility boundary used by the GUI and
need no Qt or database writes.
"""
from __future__ import annotations
import csv
from types import SimpleNamespace

from game_archive_manager.library.import_mapping import prepare_import
from game_archive_manager.library.auto_review import classify_import
from game_archive_manager.library.similarity_bulk import eligible_source_similarity_rows


def evaluate(tmp_path, source_rows, *, decisions=None, existing=()):
    csv_path = tmp_path / 'test.csv'
    with csv_path.open('w', encoding='utf-8', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(('Game Title', 'Platform', 'Downloaded / Archived',
                         'Master Games Covered', 'Logical Games Covered'))
        for title, platform in source_rows:
            writer.writerow((title, platform, 'No', '', '1'))
    snapshot = tuple(
        {'game_id': game['id'], 'version_id': version['id'],
         'title': game['title'], 'platform': version['platform']}
        for game in existing for version in game.get('versions', ())
    )
    plan = prepare_import(csv_path, existing_versions=snapshot)
    report = classify_import(plan, existing_versions=snapshot)
    return eligible_source_similarity_rows(
        plan, report, decisions or {}, existing_games=existing)


def test_manual_skip_blocks_partner_even_if_fuzzy_engine_marks_similar(tmp_path):
    eligible = evaluate(tmp_path, [('Sonic Colors (DS version)', 'DS'),
                                   ('Sonic Colors (Wii version)', 'Wii')],
                        decisions={2: SimpleNamespace(action='skip', allow_duplicate=False)})
    assert 3 not in eligible


def test_manual_skip_on_second_row_blocks_first(tmp_path):
    eligible = evaluate(tmp_path, [('Sonic Colors (DS version)', 'DS'),
                                   ('Sonic Colors (Wii version)', 'Wii')],
                        decisions={3: SimpleNamespace(action='skip', allow_duplicate=False)})
    assert 2 not in eligible


def test_manual_version_match_blocks_partner(tmp_path):
    eligible = evaluate(tmp_path, [('Sonic Colors (DS version)', 'DS'),
                                   ('Sonic Colors (Wii version)', 'Wii')],
                        decisions={2: SimpleNamespace(action='use_version', allow_duplicate=False)})
    assert 3 not in eligible


def test_existing_library_title_blocks_suffix_versions(tmp_path):
    existing = ({'id': 'g1', 'title': 'Example Adventure',
                 'versions': ({'id': 'v1', 'platform': 'PS2'},)},)
    eligible = evaluate(tmp_path,
                        [('Example Adventure (PS2 version)', 'PS2'),
                         ('Example Adventure (PS3 version)', 'PS3')],
                        existing=existing)
    assert 2 not in eligible and 3 not in eligible


def test_existing_library_title_casefold_and_whitespace(tmp_path):
    existing = ({'id': 'g1', 'title': '  EXAMPLE   Adventure ',
                 'versions': ({'id': 'v1', 'platform': 'PS2'},)},)
    eligible = evaluate(tmp_path,
                        [('Example Adventure (PS3 version)', 'PS3')],
                        existing=existing)
    assert 2 not in eligible


def test_existing_library_console_qualified_title_prevents_duplicate(tmp_path):
    existing = ({'id': 'g1', 'title': 'Example Adventure (PS2 version)',
                 'versions': ({'id': 'v1', 'platform': 'PS2'},)},)
    eligible = evaluate(tmp_path,
                        [('Example Adventure (PS3 version)', 'PS3')],
                        existing=existing)
    assert 2 not in eligible


def test_distinct_sequels_still_bulk_eligible(tmp_path):
    eligible = evaluate(tmp_path,[('Hyperdimension Neptunia','PS3'),
                                  ('Hyperdimension Neptunia mk2','PS3')])
    assert eligible == (2,3)


def test_manually_skipped_different_title_does_not_block_sequel(tmp_path):
    eligible = evaluate(tmp_path,[('Hyperdimension Neptunia','PS3'),
                                  ('Hyperdimension Neptunia mk2','PS3')],
                        decisions={2: SimpleNamespace(action='skip',allow_duplicate=False)})
    assert eligible == (3,)


def test_silent_hill_remake_remains_separate(tmp_path):
    eligible = evaluate(tmp_path,[('Silent Hill 2','PS2'),('Silent Hill 2 Remake','PS5')])
    assert eligible == (2,3)
