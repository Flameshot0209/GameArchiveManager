"""Read-only safety regression tests for large-batch import recommendations."""
import csv
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import subprocess
import sys
import time

import pytest

from game_archive_manager.library.auto_review import (
    NEW_GAME, EXACT_VERSION, OTHER_PLATFORM, SIMILAR_TITLE, SOURCE_REVIEW,
    _near, classify_import, existing_versions_from_grid,
)
from game_archive_manager.library.import_mapping import prepare_import


def plan_for(tmp_path, rows, *, existing=()):
    path = tmp_path / 'games.csv'
    with path.open('w', encoding='utf-8', newline='') as f:
        w = csv.writer(f)
        w.writerow(['Game Title', 'Platform', 'Downloaded / Archived',
                    'Master Games Covered', 'Logical Games Covered'])
        w.writerows(rows)
    return prepare_import(path, existing_versions=existing)


def entry(title, platform='PS2', game_id='g-1', version_id='v-1'):
    return {'game_id': game_id, 'version_id': version_id,
            'title': title, 'platform': platform}


def label_for(report, title):
    return next(x for x in report.rows if x.title == title)


def test_new_game_is_only_safe_create_proposal(tmp_path):
    plan = plan_for(tmp_path, [['New Game', 'PS2', 'No', '', '']])
    report = classify_import(plan, existing_versions=[])
    assert report.safe_new_rows == (2,)
    assert report.rows[0].recommendation == 'create_game'
    assert report.rows[0].category == NEW_GAME
    assert report.summary()['safe_new'] == 1
    assert report.existing_version_count == 0


def test_clean_verified_source_keeps_intent_without_file_verification(tmp_path):
    plan = plan_for(tmp_path, [['Demo', 'PS2', 'Yes', '', '']])
    assert plan.rows[0].archival_intent == 'imported_verified'
    report = classify_import(plan, existing_versions=())
    assert report.safe_new_rows == (2,)
    assert not hasattr(report.rows[0], 'file_path')


def test_same_title_same_console_in_library_is_exact_version_review(tmp_path):
    existing = [entry('Example Game')]
    plan = plan_for(tmp_path, [['example GAME', 'ps2', 'No', '', '']], existing=existing)
    r = classify_import(plan, existing_versions=existing).rows[0]
    assert r.category == EXACT_VERSION
    assert r.candidate_game_ids == ('g-1',)
    assert r.candidate_version_ids == ('v-1',)
    assert r.recommendation == 'review_duplicate_version'


def test_same_title_other_console_not_new_game(tmp_path):
    existing = [entry('Example Game', 'PS2')]
    plan = plan_for(tmp_path, [['Example Game', 'GameCube', 'No', '', '']], existing=existing)
    r = classify_import(plan, existing_versions=existing).rows[0]
    assert r.category == OTHER_PLATFORM
    assert r.candidate_game_ids == ('g-1',)
    assert r.candidate_version_ids == ()


def test_two_duplicates_same_console_both_blocked_even_first(tmp_path):
    plan = plan_for(tmp_path, [
        ['Example Game', 'PS2', 'No', '', ''],
        ['example game', 'ps2', 'No', '', ''],
    ])
    report = classify_import(plan, existing_versions=[])
    assert report.safe_new_rows == ()
    assert [x.category for x in report.rows] == [EXACT_VERSION, EXACT_VERSION]
    assert report.rows[0].related_source_rows == (3,)
    assert report.rows[1].related_source_rows == (2,)


def test_same_title_different_console_within_source_both_review(tmp_path):
    plan = plan_for(tmp_path, [
        ['Example Game', 'PS2', 'No', '', ''],
        ['Example Game', 'PSP', 'Yes', '', ''],
    ])
    report = classify_import(plan, existing_versions=())
    assert report.safe_new_rows == ()
    assert {x.category for x in report.rows} == {OTHER_PLATFORM}
    assert report.rows[0].related_source_rows == (3,)


def test_same_title_across_multiple_existing_games_keeps_all_candidates(tmp_path):
    existing = [entry('Example', 'PS2', 'g-1', 'v-1'),
                entry('Example', 'PSP', 'g-2', 'v-2')]
    plan = plan_for(tmp_path, [['Example', 'PS2', 'No', '', '']], existing=existing)
    report = classify_import(plan, existing_versions=existing)
    r = report.rows[0]
    assert r.category == EXACT_VERSION
    assert r.candidate_game_ids == ('g-1', 'g-2')
    assert r.candidate_version_ids == ('v-1',)


def test_punctuation_variation_normalizes_to_exact(tmp_path):
    existing = [entry("Tom Clancy's - Demo")]
    plan = plan_for(tmp_path, [["tom clancys demo", 'PS2', 'No', '', '']], existing=existing)
    assert classify_import(plan, existing_versions=existing).rows[0].category == EXACT_VERSION


def test_persona_5_and_royal_are_not_silently_merged(tmp_path):
    existing = [entry('Persona 5')]
    plan = plan_for(tmp_path, [['Persona 5 Royal', 'PS4', 'No', '', '']], existing=existing)
    r = classify_import(plan, existing_versions=existing).rows[0]
    assert r.category == SIMILAR_TITLE
    assert r.recommendation == 'manual_review'
    assert r.candidate_game_ids == ('g-1',)
    assert 'identical' in r.explanation


def test_kingdom_hearts_sequel_stays_separate_from_exact_version(tmp_path):
    existing = [entry('Kingdom Hearts')]
    plan = plan_for(tmp_path, [['Kingdom Hearts II', 'PS2', 'No', '', '']], existing=existing)
    r = classify_import(plan, existing_versions=existing).rows[0]
    assert r.category != EXACT_VERSION
    assert r.category != OTHER_PLATFORM
    assert r.recommendation != 'review_duplicate_version'


def test_final_fantasy_sequels_never_classified_identical(tmp_path):
    existing = [entry('Final Fantasy VII')]
    plan = plan_for(tmp_path, [['Final Fantasy VIII', 'PS1', 'No', '', '']], existing=existing)
    r = classify_import(plan, existing_versions=existing).rows[0]
    assert r.category in (NEW_GAME, SIMILAR_TITLE)


def test_the_title_variation_is_flagged(tmp_path):
    existing = [entry('The Last of Us')]
    plan = plan_for(tmp_path, [['Last of Us', 'PS3', 'No', '', '']], existing=existing)
    r = classify_import(plan, existing_versions=existing).rows[0]
    assert r.category == SIMILAR_TITLE


def test_near_title_within_batch_both_stay_out_of_bulk(tmp_path):
    plan = plan_for(tmp_path, [
        ['Persona 5', 'PS3', 'No', '', ''],
        ['Persona 5 Royal', 'PS4', 'No', '', ''],
    ])
    report = classify_import(plan, existing_versions=())
    assert report.safe_new_rows == ()
    assert {x.category for x in report.rows} == {SIMILAR_TITLE}
    assert report.rows[0].related_source_rows == (3,)


def test_unrelated_titles_remain_independent(tmp_path):
    plan = plan_for(tmp_path, [['Metroid', 'GBA', 'No', '', ''],
                                  ['Zelda', 'Wii', 'No', '', '']])
    report = classify_import(plan, existing_versions=())
    assert report.safe_new_rows == (2, 3)


def test_compilation_is_never_bulk_approved(tmp_path):
    plan = plan_for(tmp_path, [['Two Games Collection', 'PS2', 'Yes',
                                    'Game One | Game Two', '2']])
    r = classify_import(plan, existing_versions=()).rows[0]
    assert r.category == SOURCE_REVIEW
    assert r.recommendation == 'manual_review'


def test_missing_title_and_unknown_status_are_never_approved(tmp_path):
    plan = plan_for(tmp_path, [
        ['', 'PS2', 'No', '', ''],
        ['Example', 'PS3', 'maybe', '', ''],
    ])
    report = classify_import(plan, existing_versions=[])
    assert report.safe_new_rows == ()
    assert [x.category for x in report.rows] == [SOURCE_REVIEW, SOURCE_REVIEW]


def test_missing_platform_is_not_approved(tmp_path):
    plan = plan_for(tmp_path, [['Demo', '', 'No', '', '']])
    assert classify_import(plan, existing_versions=[]).rows[0].category == SOURCE_REVIEW


def test_existing_plan_candidate_missing_from_snapshot_fails_closed(tmp_path):
    existing = [entry('Match')]
    plan = plan_for(tmp_path, [['Match', 'PS2', 'No', '', '']], existing=existing)
    report = classify_import(plan, existing_versions=[])
    assert report.rows[0].category == SOURCE_REVIEW
    assert report.safe_new_rows == ()


def test_existing_entries_require_fields(tmp_path):
    plan = plan_for(tmp_path, [['Demo', 'PS2', 'No', '', '']])
    with pytest.raises(ValueError, match='game_id'):
        classify_import(plan, existing_versions=[{'title':'Demo','platform':'PS2'}])
    with pytest.raises(ValueError, match='version_id'):
        classify_import(plan, existing_versions=[entry('Demo', version_id=12)])
    with pytest.raises(ValueError, match='Duplicate'):
        classify_import(plan, existing_versions=[entry('Demo'), entry('Demo')])


def test_existing_snapshot_is_required(tmp_path):
    plan = plan_for(tmp_path, [['Demo', 'PS2', 'No', '', '']])
    with pytest.raises(ValueError, match='snapshot'):
        classify_import(plan, existing_versions=None)


def test_bad_similarity_limit_rejected(tmp_path):
    plan = plan_for(tmp_path, [['Demo', 'PS2', 'No', '', '']])
    for val in (0, -1, True, 2.5):
        with pytest.raises(ValueError):
            classify_import(plan, existing_versions=[], max_similarity_candidates=val)


def test_large_buckets_fail_closed_without_huge_scan(tmp_path):
    rows = [[f'Adventure of Fantasy {i:04d}', 'PS2', 'No', '', ''] for i in range(40)]
    plan = plan_for(tmp_path, rows)
    report = classify_import(plan, existing_versions=[], max_similarity_candidates=8)
    assert len(report.truncated_similarity_rows) == 40
    assert not report.safe_new_rows
    assert all(r.category == SIMILAR_TITLE for r in report.rows)


def test_source_can_be_1000_games_and_original_not_touched(tmp_path):
    rows = [[f'Unique Puzzle {i:04d}', 'PS2', 'No', '', ''] for i in range(1000)]
    plan = plan_for(tmp_path, rows)
    before = Path(plan.source_file).read_bytes()
    start = time.monotonic()
    report = classify_import(plan, existing_versions=[])
    assert time.monotonic() - start < 20
    assert len(report.rows) == 1000
    assert Path(plan.source_file).read_bytes() == before
    # All share a token, so a bounded scan must fail closed for large sets.
    assert not report.safe_new_rows
    assert len(report.truncated_similarity_rows) == 1000


def test_1000_non_overlapping_titles_bulk_eligible(tmp_path):
    # Distinct token families: prefix+number joined as one word, no shared tokens.
    rows = [[f'GameID{i:05d}', 'PS2', 'No', '', ''] for i in range(1000)]
    plan = plan_for(tmp_path, rows)
    report = classify_import(plan, existing_versions=[])
    assert len(report.safe_new_rows) == 1000
    assert report.summary() == {'total':1000, 'safe_new':1000,
                                'exact_version':0, 'other_platform':0,
                                'similar_title':0, 'source_review':0}


def test_report_exposes_immutable_output_and_deterministic_order(tmp_path):
    plan = plan_for(tmp_path, [['One', 'PS2', 'No', '', ''],
                                  ['Two', 'PS3', 'No', '', '']])
    a = classify_import(plan, existing_versions=[])
    b = classify_import(plan, existing_versions=[])
    assert a == b
    assert isinstance(a.rows, tuple)
    with pytest.raises(Exception):
        a.rows[0].category = SOURCE_REVIEW


def test_grid_conversion_includes_versions_as_independent_matches():
    grid = [{'id':'g0','title':'Game','versions':[
        {'id':'v0','platform':'PS2'}, {'id':'v1','platform':'PSP'}]}]
    assert existing_versions_from_grid(grid) == (
        {'game_id':'g0','title':'Game','platform':'PS2','version_id':'v0'},
        {'game_id':'g0','title':'Game','platform':'PSP','version_id':'v1'},
    )


def test_cli_read_only_against_csv(tmp_path):
    plan = plan_for(tmp_path, [['Example Game', 'PS2', 'No', '', '']])
    result = subprocess.run([sys.executable, '-m', 'game_archive_manager.library.auto_review',
                             str(plan.source_file)], capture_output=True, text=True,
                            timeout=12)
    assert result.returncode == 0, result.stderr
    assert '"safe_new": 1' in result.stdout
    assert '"create_game"' in result.stdout


def test_no_new_files_or_db_writes_during_classification(tmp_path):
    plan = plan_for(tmp_path, [['Clean', 'PS2', 'No', '', '']])
    initial = {p.name for p in tmp_path.iterdir()}
    before = sha256(Path(plan.source_file).read_bytes()).hexdigest()
    classify_import(plan, existing_versions=[])
    assert {p.name for p in tmp_path.iterdir()} == initial
    assert sha256(Path(plan.source_file).read_bytes()).hexdigest() == before
